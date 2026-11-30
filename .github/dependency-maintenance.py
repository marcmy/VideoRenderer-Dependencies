"""Fast dependency-repository contracts. No runtime downloads or publishing."""
import argparse
import copy
import re
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = 'marcmy/VideoRenderer'
REPOSITORY = SOURCE + '-Dependencies'
SHA = re.compile(r'[0-9a-f]{40}')
ACTIONS = {'actions/checkout', 'actions/setup-python', 'actions/upload-artifact', 'actions/download-artifact'}


class UniqueLoader(yaml.BaseLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ValueError('Duplicate YAML key: ' + str(key))
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_actions(document):
    require(document.get('permissions') == {'contents': 'read'}, 'Workflow must default to read-only contents')
    for name, job in document['jobs'].items():
        if 'uses' in job:
            continue
        for step in job.get('steps', []):
            if 'uses' not in step:
                continue
            owner, revision = step['uses'].rsplit('@', 1)
            require(owner in ACTIONS and SHA.fullmatch(revision), 'External actions require reviewed full SHA pins')
            if owner == 'actions/checkout':
                require(step.get('with', {}).get('persist-credentials') == 'false', 'Checkout must not persist credentials')


def check_publisher(document):
    check_actions(document)
    require(set(document.get('on', {})) == {'workflow_dispatch'}, 'Publication must remain manual')
    jobs = document['jobs']
    require(set(jobs) == {'plan', 'runtime', 'models', 'maxine', 'publish'}, 'Unexpected publication job')
    plan = jobs['plan']
    source_steps = [step for step in plan['steps'] if step.get('id') == 'source']
    require(len(source_steps) == 1, 'Missing source approval gate')
    gate = source_steps[0]
    approved = gate['env']['APPROVED_SOURCE_REF']
    require(SHA.fullmatch(approved), 'Approved source must be a literal full SHA')
    expected = ("github.repository == '" + REPOSITORY + "' && (github.ref == 'refs/heads/main' || "
                "startsWith(github.ref, 'refs/tags/dependency-source-" + approved + "-'))")
    require(plan.get('if') == expected, 'Publication context is not bound to the approved source')
    require(gate['env']['SOURCE_REF'] == '${{ inputs.source_ref }}', 'Dispatch must be checked as data')
    require(gate.get('run') == 'python tools/Dev/dependencies.py approve-source --source-ref "$SOURCE_REF" --approved-ref "$APPROVED_SOURCE_REF"', 'Missing exact source check')
    require(plan['steps'].index(gate) < next(i for i, step in enumerate(plan['steps']) if step.get('id') == 'plan'), 'Approval must precede planning')
    for name, job in jobs.items():
        require(job.get('permissions', document['permissions']) == {'contents': 'write' if name == 'publish' else 'read'}, 'Only publisher may write repository contents')
        if 'uses' in job:
            builder = 'rife-runtime' if name == 'runtime' else 'rife-model'
            require(job['uses'] == SOURCE + '/.github/workflows/' + builder + '.yml@' + approved, 'Builder definition differs from approved source')
            require(job['with'] == {'source_repository': SOURCE, 'source_ref': approved}, 'Builder source is not approved')
            require(job.get('needs') == 'plan', 'Builder must depend on approval')
        else:
            for step in job.get('steps', []):
                if step.get('uses', '').startswith('actions/checkout@'):
                    require(step['with'].get('repository') == SOURCE and step['with'].get('ref') == approved, 'Checkout source must be the literal approved commit')
    require(jobs['maxine'].get('needs') == 'plan', 'Maxine must depend on approval')
    require(set(jobs['publish']['needs']) == {'plan', 'runtime', 'models', 'maxine'}, 'Publisher must depend on approved builders')
    require(jobs['publish']['if'].startswith("always() && needs.plan.outputs.needed == 'true'"), 'No publication without successful planning')


def check_zizmor(document):
    # This audit may publish SARIF, never repository contents or release assets.
    require(document.get('permissions') == {}, 'Audit workflow must default to no permissions')
    require(document.get('on') == {
        'workflow_dispatch': '', 'pull_request': '', 'push': {'branches': ['main']},
        'schedule': [{'cron': '23 7 * * 1'}],
    }, 'Unexpected audit triggers')
    require(set(document) == {'name', 'on', 'permissions', 'jobs'}, 'Unexpected audit workflow configuration')
    jobs = document['jobs']
    require(set(jobs) == {'zizmor-pr', 'zizmor'}, 'Unexpected audit job')
    for name, job in jobs.items():
        pr = name == 'zizmor-pr'
        expected_if = ("github.event_name == 'pull_request'" if pr else
                       "github.event_name != 'pull_request' && github.ref_name == github.event.repository.default_branch")
        expected_permissions = {'contents': 'read'} if pr else {'contents': 'read', 'security-events': 'write'}
        require(set(job) == {'name', 'if', 'runs-on', 'timeout-minutes', 'permissions', 'steps'}, 'Unexpected audit job configuration')
        require(job['if'] == expected_if, 'Audit must preserve event and branch boundaries')
        require(job['permissions'] == expected_permissions, 'Audit permissions exceed reviewed scope')
        require(job['runs-on'] == 'ubuntu-24.04' and job['timeout-minutes'] == '10', 'Unexpected audit runner or timeout')
        require(len(job['steps']) == 2, 'Unexpected audit step')
        checkout, audit = job['steps']
        for step, action in [(checkout, 'actions/checkout'), (audit, 'zizmorcore/zizmor-action')]:
            owner, revision = step.get('uses', '@').rsplit('@', 1)
            require(owner == action and SHA.fullmatch(revision), 'Audit actions require reviewed full SHA pins')
        require(set(checkout) == {'name', 'uses', 'with'} and checkout['with'] == {'persist-credentials': 'false'},
                'Audit checkout must use current revision without persistent credentials')
        require(set(audit) == ({'name', 'uses', 'with', 'continue-on-error'} if pr else {'name', 'uses', 'with'}),
                'Unexpected scanner configuration')
        inputs = dict(audit['with'])
        version = inputs.pop('version', '')
        require(re.fullmatch(r'v?\d+\.\d+\.\d+', version), 'Scanner version must be pinned')
        expected_inputs = {'min-severity': 'medium', 'min-confidence': 'high'}
        if pr:
            require(audit['continue-on-error'] == 'true', 'PR findings must remain advisory')
            expected_inputs.update({'advanced-security': 'false', 'annotations': 'true'})
        require(inputs == expected_inputs, 'Unexpected scanner inputs or token override')


class ContractTests(unittest.TestCase):
    publisher = None
    zizmor = None

    def test_valid_configuration(self):
        check_publisher(self.publisher)

    def test_reject_broken_boundaries(self):
        def checkout_input(doc): doc['jobs']['plan']['steps'][0]['with']['ref'] = '${{ inputs.source_ref }}'
        def builder_mismatch(doc): doc['jobs']['runtime']['uses'] = SOURCE + '/.github/workflows/rife-runtime.yml@' + 'b'*40
        def builder_input(doc): doc['jobs']['models']['with']['source_ref'] = '${{ inputs.source_ref }}'
        def extra_write(doc): doc['jobs']['plan']['permissions'] = {'contents': 'write'}
        def persisted_token(doc): doc['jobs']['maxine']['steps'][0]['with']['persist-credentials'] = 'true'
        def floating_action(doc): doc['jobs']['plan']['steps'][0]['uses'] = 'actions/checkout@v7'
        def automatic_publish(doc): doc['on']['pull_request'] = ''
        def weak_context(doc): doc['jobs']['plan']['if'] += ' || true'
        def no_gate(doc): doc['jobs']['plan']['steps'][1]['run'] = 'echo approved'
        for mutation in [checkout_input, builder_mismatch, builder_input, extra_write, persisted_token,
                         floating_action, automatic_publish, weak_context, no_gate]:
            with self.subTest(mutation=mutation.__name__):
                document = copy.deepcopy(self.publisher)
                mutation(document)
                with self.assertRaises(ValueError): check_publisher(document)

    def test_valid_audit(self):
        check_zizmor(self.zizmor)

    def test_reject_unsafe_audit(self):
        def pr_write(doc): doc['jobs']['zizmor-pr']['permissions']['security-events'] = 'write'
        def publish_write(doc): doc['jobs']['zizmor']['permissions']['contents'] = 'write'
        def unsafe_event(doc): doc['on']['pull_request_target'] = ''
        def unsafe_guard(doc): doc['jobs']['zizmor']['if'] += ' || true'
        def floating_action(doc): doc['jobs']['zizmor']['steps'][1]['uses'] = 'zizmorcore/zizmor-action@v0.8.1'
        def extra_step(doc): doc['jobs']['zizmor']['steps'].append({'run': 'echo unexpected'})
        def token_override(doc): doc['jobs']['zizmor']['steps'][1]['with']['token'] = 'unexpected'
        def persisted_token(doc): doc['jobs']['zizmor-pr']['steps'][0]['with']['persist-credentials'] = 'true'
        for mutation in [pr_write, publish_write, unsafe_event, unsafe_guard, floating_action, extra_step,
                         token_override, persisted_token]:
            with self.subTest(mutation=mutation.__name__):
                document = copy.deepcopy(self.zizmor)
                mutation(document)
                with self.assertRaises(ValueError): check_zizmor(document)

    def test_reject_duplicate_security_keys(self):
        with self.assertRaises(ValueError):
            yaml.load('permissions: {contents: read, contents: write}', Loader=UniqueLoader)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    documents = {path.name: yaml.load(path.read_text(), Loader=UniqueLoader)
                 for path in sorted((ROOT/'.github/workflows').glob('*.yml'))}
    require(set(documents) == {'publish.yml', 'validate.yml', 'zizmor.yml'}, 'Unexpected workflow requires explicit maintenance review')
    check_publisher(documents['publish.yml'])
    check_zizmor(documents['zizmor.yml'])
    check_actions(documents['validate.yml'])
    validation = documents['validate.yml']
    require(set(validation['on']) == {'pull_request', 'push', 'workflow_dispatch'}, 'Missing maintenance validation triggers')
    require(set(validation['jobs']) == {'validate'}, 'Unexpected validation job')
    require(validation['jobs']['validate'].get('permissions', validation['permissions']) == {'contents': 'read'}, 'Validation must remain unprivileged')
    updates = yaml.load((ROOT/'.github/dependabot.yml').read_text(), Loader=UniqueLoader)['updates']
    actions = next(update for update in updates if update['package-ecosystem'] == 'github-actions')
    require(any(item['dependency-name'] == SOURCE + '*' for item in actions.get('ignore', [])), 'Dependabot must preserve approved renderer workflow pins')
    print('Workflow syntax, action pins, source binding and permissions verified.')
    if args.self_test:
        ContractTests.publisher = documents['publish.yml']
        ContractTests.zizmor = documents['zizmor.yml']
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ContractTests))
        if not result.wasSuccessful(): raise SystemExit(1)


if __name__ == '__main__':
    main()
