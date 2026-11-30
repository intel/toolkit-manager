'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const manifest = require('./toolkit-components.json');
const policy = require('./toolkit-upgrade-policy.json');
const { makeMatrix } = require('./make-upgrade-matrix.cjs');
const { buildPlan, publish, githubRequest, publishValidated, runFresh } = require('./upgrade-pr.cjs');

const root = path.join(__dirname, `.upgrade-pr-test-${process.pid}`);
const source = path.join(root, 'source');
const values = [
  ['v1.0.10', 'v1.0.10'], ['1.3.0', '1.3.0'],
  ['rayproject/ray:2.40.0-py312', 'rayproject/ray:2.40.0-py312', '2.40.0'],
  ['0.1.6', '0.1.6', 'v0.1.6'], ['16', 'pg16', 'pgvector/pgvector:pg16'],
  ['7.4.0-v8', 'redis/redis-stack-server:7.4.0-v8'],
  ['docker.litellm.ai/berriai/litellm:v1.83.14-stable.patch.2'],
  ['flowiseai/flowise:3.1.2'], ['bitnamilegacy/clickhouse:25.2.1'],
  ['bitnamilegacy/minio:2024.12.18'],
  ['langfuse/langfuse:3.106.1', 'langfuse/langfuse-worker:3.106.1'],
  ['vllm/vllm-openai-cpu:v0.28.0'], ['openvino/model_server:2025.4.1', 'openvino/model_server:2025.4.1-py'],
  ['v4.44.1'],
];
const lines = [
  ['agent_sandbox_version: "%s"', 'agent_sandbox_version: "%s"'],
  ['kuberay_operator_version: "%s"', 'kuberay_operator_version: "%s"'],
  ['kuberay_ray_image: "%s"', 'rayImage: %s', 'appVersion: "%s"'],
  ['openshell_chart_version: "%s"', 'openshell_image_tag: "%s"', 'openshell_release_tag: "%s"'],
  ['pgvector_version: "%s"', 'tag: %s', 'image: %s'],
  ['tag: "%s"', 'image: %s'], ['image: %s'], ['image: %s'], ['image: %s'], ['image: %s'],
  ['image: %s', 'image: %s'], ['VLLM_IMAGE="%s"'], ['OVMS_IMAGE="%s"', 'OVMS_IMAGE_PY="%s"'],
  ['local yq_version="%s"'],
];

function git(...args) {
  const result = spawnSync('git', args, { cwd: source, encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim();
}

function fixture() {
  fs.mkdirSync(source, { recursive: true });
  manifest.components.forEach((component, i) => component.refs.forEach((ref, j) => {
    const file = path.join(source, ref.file);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.appendFileSync(file, lines[i][j].replace('%s', values[i][j]) + '\n');
  }));
  fs.mkdirSync(path.join(source, '.github'), { recursive: true });
  fs.writeFileSync(path.join(source, '.github', 'CODEOWNERS'), '* @alice @bob @intel/toolkit-maintainers\n');
  fs.writeFileSync(path.join(source, 'CODEOWNERS'), '* @root-owner\n');
  fs.mkdirSync(path.join(source, 'docs'), { recursive: true });
  fs.writeFileSync(path.join(source, 'docs', 'CODEOWNERS'), '* @docs-owner\n');
  git('init', '-q');
  git('config', 'user.name', 'test');
  git('config', 'user.email', 'test@example.invalid');
  git('add', '.');
  git('commit', '-qm', 'fixture');
  const sourceCommit = git('rev-parse', 'HEAD');
  const components = { repository: manifest.repository, sourceCommit, generatedAt: 'test',
    components: manifest.components.map((definition, i) => ({
      component: definition.name, status: 'ok', version: 'v9.0.0', url: 'https://example.invalid',
      currentReferences: definition.refs.map((ref, j) => ({ file: ref.file, value: values[i][j] })),
    })) };
  const files = [], upgrades = [];
  components.components.forEach((row, i) => row.currentReferences.forEach((ref, j) => {
    const name = policy[row.component].dependencies[j];
    if (!name) return;
    const currentValue = ref.value.split(':').at(-1);
    const update = i === 0 ? [{ newValue: 'v1.0.12' }] : [];
    files.push({ packageFile: ref.file, deps: [{ packageName: name, currentValue,
      datasource: i === 0 ? 'github-releases' : 'docker', updates: update }] });
    if (update.length) upgrades.push({ packageName: name, packageFile: ref.file, currentValue,
      newValue: 'v1.0.12', datasource: 'github-releases' });
  }));
  const logs = [{ level: 30, report: { problems: [], repositories: {
    [manifest.repository]: { problems: [], packageFiles: { fixture: files },
      branches: [{ branchName: 'renovate/agent-sandbox', upgrades }] },
  } } }];
  return { components, logs, sourceCommit };
}

function evidence(components, logs) {
  const matrix = makeMatrix(components, logs);
  const info = { repository: manifest.repository, commit: components.sourceCommit, mode: 'upstream' };
  matrix.validationSource = info;
  const row = matrix.components[0], proposal = row.proposals[0];
  row.validation.static = row.validation.artifactDigests = row.validation.security = 'passed';
  proposal.staticValidation = proposal.artifactValidation = proposal.securityValidation = 'passed';
  const id = { component: row.component, branch: proposal.branch, status: 'passed' };
  const image = `registry.example/image@sha256:${'a'.repeat(64)}`;
  const staticReport = { status: 'passed', sourceCommit: components.sourceCommit,
    discoverySourceCommit: components.sourceCommit, validationSource: info, baseline: { status: 'passed', checks: [{ status: 'passed' }] },
    candidates: [{ ...id, checks: [{ status: 'passed' }] }] };
  const artifacts = { status: 'passed', discoverySourceCommit: components.sourceCommit, validationSource: info,
    results: [{ ...id, artifacts: [{ type: 'image', platform: 'linux/amd64', immutableReference: image }] }],
    limitations: ['Image layers not pulled'] };
  const security = { status: 'passed', discoverySourceCommit: components.sourceCommit, validationSource: info,
    results: [{ ...id, images: [{ reference: image, status: 'passed', findings: [] }] }],
    limitations: ['Not a security certification'] };
  return { matrix, staticReport, artifacts, security };
}

function replaceCodeowners(files, components, logs) {
  for (const file of ['.github/CODEOWNERS', 'CODEOWNERS', 'docs/CODEOWNERS']) {
    fs.rmSync(path.join(source, file), { force: true });
  }
  for (const [file, contents] of Object.entries(files)) {
    const target = path.join(source, file);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, contents);
  }
  git('add', '-A');
  git('commit', '-qm', 'change CODEOWNERS fixture');
  components.sourceCommit = git('rev-parse', 'HEAD');
  return evidence(components, logs);
}

function testGitHubAuthentication() {
  const bin = path.join(root, 'bin');
  const capture = path.join(root, 'curl-config.txt');
  fs.mkdirSync(bin, { recursive: true });
  fs.writeFileSync(path.join(bin, 'curl'), '#!/bin/sh\ncat > "$CURL_CAPTURE"\nprintf "{}\\n200"\n', { mode: 0o755 });
  const oldPath = process.env.PATH, oldCapture = process.env.CURL_CAPTURE, oldToken = process.env.RENOVATE_TOKEN;
  process.env.PATH = `${bin}:${oldPath || ''}`;
  process.env.CURL_CAPTURE = capture;
  process.env.RENOVATE_TOKEN = 'test_token';
  try {
    assert.deepEqual(githubRequest('GET', '/user'), { status: 200, body: {} });
    const config = fs.readFileSync(capture, 'utf8');
    assert.match(config, /Authorization: Bearer test_token/);
    assert.doesNotMatch(config, /Authorization: \*{6}/);
  } finally {
    if (oldPath === undefined) delete process.env.PATH;
    else process.env.PATH = oldPath;
    if (oldCapture === undefined) delete process.env.CURL_CAPTURE;
    else process.env.CURL_CAPTURE = oldCapture;
    if (oldToken === undefined) delete process.env.RENOVATE_TOKEN;
    else process.env.RENOVATE_TOKEN = oldToken;
  }
}

function main() {
  testGitHubAuthentication();
  const { components, logs } = fixture();
  let e = evidence(components, logs);
  const plan = () => buildPlan(source, components, logs, e.matrix, e.staticReport, e.artifacts, e.security);
  let plans = plan();
  assert.equal(plans.length, 1);
  assert.equal(plans[0].files.length, 2);
  assert(plans[0].files.every(file => file.content.includes('v1.0.12')));
  assert.match(plans[0].body, /Human review required.*Deployment, smoke tests, and rollback have NOT been validated/);
  assert.match(plans[0].body, /Do not auto-merge/);
  assert.deepEqual(plans[0].reviewers, ['alice', 'bob']);
  assert.deepEqual(plans[0].teams, ['toolkit-maintainers']);
  e = replaceCodeowners({ CODEOWNERS: '* @root-owner\n', 'docs/CODEOWNERS': '* @docs-owner\n' }, components, logs);
  assert.deepEqual(plan()[0].reviewers, ['root-owner']);
  e = replaceCodeowners({ 'docs/CODEOWNERS': '* @docs-owner\n' }, components, logs);
  assert.deepEqual(plan()[0].reviewers, ['docs-owner']);
  e = replaceCodeowners({
    'docs/CODEOWNERS': '/definitely-not-a-changed-file/** @owner\n',
  }, components, logs);
  assert.throws(plan, /No eligible CODEOWNERS owner matches changed file/);
  e = replaceCodeowners({}, components, logs);
  assert.throws(plan, /No CODEOWNERS file found/);
  e = replaceCodeowners({
    'docs/CODEOWNERS': `/${plans[0].files[0].file} @only-one-file\n`,
  }, components, logs);
  assert.throws(plan, /No eligible CODEOWNERS owner matches changed file/);
  e = replaceCodeowners({
    'docs/CODEOWNERS': '* @docs-owner\n',
    CODEOWNERS: '* @root-owner\n',
    '.github/CODEOWNERS': '* @alice @bob @intel/toolkit-maintainers\n',
  }, components, logs);
  plans = plan();
  assert.deepEqual(plans[0].reviewers, ['alice', 'bob']);
  assert.deepEqual(plans[0].teams, ['toolkit-maintainers']);
  const mutated = structuredClone(e.matrix);
  mutated.components[0].proposals[0].changes[0].newValue = 'v9.0.0';
  assert.throws(() => buildPlan(source, components, logs, mutated, e.staticReport, e.artifacts, e.security), /differs from discovery/);
  const extra = structuredClone(logs);
  extra[0].report.repositories[manifest.repository].branches[0].upgrades.push({
    packageName: 'other', packageFile: 'other', currentValue: '1', newValue: '2', datasource: 'docker',
  });
  assert.throws(() => buildPlan(source, components, extra, e.matrix, e.staticReport, e.artifacts, e.security), /unrelated/);
  const wrong = structuredClone(e.security);
  wrong.results[0].images[0].reference = 'other';
  assert.throws(() => buildPlan(source, components, logs, e.matrix, e.staticReport, e.artifacts, wrong), /Image scan evidence/);
  const mixedLogs = structuredClone(logs);
  const repository = mixedLogs[0].report.repositories[manifest.repository];
  const yqFile = manifest.components.find(component => component.name === 'yq installer utility').refs[0].file;
  const yqDep = repository.packageFiles.fixture.find(file =>
    file.packageFile === yqFile && file.deps[0].packageName === 'mikefarah/yq').deps[0];
  yqDep.datasource = 'github-releases';
  yqDep.updates = [{ newValue: 'v4.45.0' }];
  repository.branches.push({ branchName: 'renovate/yq', upgrades: [{
    packageName: 'mikefarah/yq', packageFile: yqFile, currentValue: 'v4.44.1',
    newValue: 'v4.45.0', datasource: 'github-releases',
  }] });
  const mixed = evidence(components, mixedLogs);
  const yq = mixed.matrix.components.find(row => row.component === 'yq installer utility');
  yq.validation.static = yq.validation.artifactDigests = 'passed';
  yq.validation.security = 'not-applicable-no-container-images';
  yq.proposals[0].staticValidation = yq.proposals[0].artifactValidation = 'passed';
  yq.proposals[0].securityValidation = 'not-applicable-no-container-images';
  const yqId = { component: yq.component, branch: yq.proposals[0].branch };
  mixed.staticReport.candidates.push({ ...yqId, status: 'passed', checks: [{ status: 'passed' }] });
  mixed.artifacts.results.push({ ...yqId, status: 'passed', artifacts: [{ type: 'binary-metadata' }] });
  mixed.security.results.push({ ...yqId, status: 'not-applicable-no-container-images', images: [] });
  mixed.security.status = 'blocked-vulnerabilities';
  mixed.security.results[0].status = 'blocked-vulnerabilities';
  mixed.security.results[0].images[0].status = 'blocked-vulnerabilities';
  mixed.security.results[0].images[0].findings = [{ severity: 'HIGH' }];
  mixed.matrix.components[0].proposals[0].securityValidation = 'blocked-vulnerabilities';
  assert.deepEqual(buildPlan(source, components, mixedLogs, mixed.matrix, mixed.staticReport,
    mixed.artifacts, mixed.security).map(item => item.component), ['yq installer utility']);
  const failedScan = structuredClone(mixed.security);
  failedScan.status = 'failed';
  failedScan.results[0].status = 'failed';
  assert.throws(() => buildPlan(source, components, mixedLogs, mixed.matrix, mixed.staticReport,
    mixed.artifacts, failedScan), /Security gate/);
  const missingScan = structuredClone(mixed.security);
  missingScan.results.pop();
  assert.throws(() => buildPlan(source, components, mixedLogs, mixed.matrix, mixed.staticReport,
    mixed.artifacts, missingScan), /coverage mismatch/);
  const falsePass = structuredClone(mixed.security);
  falsePass.status = 'passed';
  assert.throws(() => buildPlan(source, components, mixedLogs, mixed.matrix, mixed.staticReport,
    mixed.artifacts, falsePass), /summary does not match/);
  const unmerged = structuredClone(e.matrix);
  unmerged.validationSource.mode = 'unmerged-redis-fix';
  assert.throws(() => buildPlan(source, components, logs, unmerged, e.staticReport, e.artifacts, e.security), /upstream/);
  fs.appendFileSync(path.join(source, 'config.yaml'), '# dirty\n');
  assert.throws(plan, /clean/);
  git('checkout', '--', 'config.yaml');

  const sourceCommit = components.sourceCommit;
  const tree = 'b'.repeat(40), commit = 'c'.repeat(40), baseTree = 'd'.repeat(40);
  let created = false, calls = [], requestedUsers = [], requestedTeams = [], reviewHistory = [];
  const pr = { state: 'open', draft: true, number: 1, title: plans[0].title, body: plans[0].body,
    html_url: 'https://github.com/intel/agent-toolkit/pull/1',
    base: { ref: 'main', repo: { full_name: manifest.repository } },
    head: { ref: plans[0].branch, sha: commit, repo: { full_name: 'bot/fork' } } };
  const request = (method, endpoint, data) => {
    calls.push([method, endpoint, data]);
    if (endpoint === '/user') return { status: 200, body: { login: 'bot' } };
    if (endpoint === '/repos/bot/fork') return { status: 200, body: {
      full_name: 'bot/fork', fork: true, parent: { full_name: manifest.repository }, permissions: { push: true },
    } };
    if (endpoint.endsWith('/git/ref/heads/main')) return { status: 200, body: { object: { sha: sourceCommit } } };
    if (endpoint.endsWith(`/git/commits/${sourceCommit}`)) return { status: 200, body: { sha: sourceCommit, tree: { sha: baseTree } } };
    if (endpoint.endsWith('/git/trees')) return { status: 201, body: { sha: tree } };
    if (endpoint.endsWith(`/git/ref/heads/${plans[0].branch}`)) return created ?
      { status: 200, body: { object: { sha: commit } } } : { status: 404, body: {} };
    if (endpoint.endsWith(`/git/commits/${commit}`)) return { status: 200, body: { tree: { sha: tree }, parents: [{ sha: sourceCommit }] } };
    if (endpoint.endsWith('/git/commits')) return { status: 201, body: { sha: commit } };
    if (endpoint.endsWith('/git/refs')) { created = true; return { status: 201, body: {} }; }
    if (endpoint.endsWith('/requested_reviewers')) {
      if (method === 'POST') {
        requestedUsers.push(...data.reviewers);
        requestedTeams.push(...data.team_reviewers);
        return { status: 201, body: {} };
      }
      return { status: 200, body: {
        users: requestedUsers.map(login => ({ login })),
        teams: requestedTeams.map(slug => ({ slug })),
      } };
    }
    if (endpoint.includes('/reviews?')) return { status: 200, body: reviewHistory };
    if (endpoint.includes('/pulls?')) return { status: 200, body: created && calls.some(c => c[0] === 'POST' && c[1].endsWith('/pulls')) ? [pr] : [] };
    if (endpoint.endsWith('/pulls')) {
      assert.equal(data.draft, true);
      return { status: 201, body: pr };
    }
    throw new Error(`Unexpected API request: ${method} ${endpoint}`);
  };
  assert.deepEqual(publish(plans, 'bot/fork', request), [pr.html_url]);
  assert.deepEqual(publish(plans, 'bot/fork', request), [pr.html_url]);
  assert.equal(calls.filter(c => c[0] === 'POST' && c[1].endsWith('/pulls')).length, 1);
  assert.equal(calls.filter(c => c[0] === 'POST' && c[1].endsWith('/git/refs')).length, 1);
  assert.equal(calls.filter(c => c[0] === 'POST' && c[1].endsWith('/pulls'))[0][2].draft, true);
  const reviewerRequests = calls.filter(c => c[0] === 'POST' && c[1].endsWith('/requested_reviewers'));
  assert.equal(reviewerRequests.length, 1);
  assert.deepEqual(reviewerRequests[0][2], {
    reviewers: ['alice', 'bob'], team_reviewers: ['toolkit-maintainers'],
  });
  requestedUsers = ['bob'];
  reviewHistory = [{ state: 'APPROVED', user: { login: 'alice' } }];
  assert.deepEqual(publish(plans, 'bot/fork', request), [pr.html_url]);
  assert.equal(calls.filter(c => c[0] === 'POST' && c[1].endsWith('/requested_reviewers')).length, 1);
  requestedUsers = [];
  reviewHistory = [];
  assert.throws(() => publish(plans, 'bot/fork', (method, endpoint, data) =>
    endpoint.endsWith('/requested_reviewers') && method === 'POST' ?
      { status: 403, body: {} } : request(method, endpoint, data)), /HTTP 403/);
  assert.deepEqual(publishValidated(source, components, logs, e.matrix, e.staticReport,
    e.artifacts, e.security, 'bot/fork', request), [pr.html_url]);
  const wrongProvenance = structuredClone(e.staticReport);
  wrongProvenance.discoverySourceCommit = 'e'.repeat(40);
  assert.throws(() => publishValidated(source, components, logs, e.matrix, wrongProvenance,
    e.artifacts, e.security, 'bot/fork', () => { throw new Error('Unexpected network'); }), /provenance failed/);
  assert.throws(() => publish(plans, 'bot/fork', (method, endpoint, data) =>
    endpoint.endsWith('/git/ref/heads/main') ? { status: 200, body: { object: { sha: 'e'.repeat(40) } } } :
      request(method, endpoint, data)), /main changed/);
  assert.equal(calls.some(c => /\/merge$/.test(c[1])), false);
  const output = path.join(root, 'out');
  assert.throws(() => runFresh(source, components, logs, output, 'bot/fork', {
    validate: () => ({ status: 'failed' }), request: () => { throw new Error('Unexpected network'); },
  }), /Static gate failed/);
  assert(fs.existsSync(path.join(output, 'static.json')));
  console.log('upgrade PR tests passed');
}

try { main(); } finally { fs.rmSync(root, { recursive: true, force: true }); }
