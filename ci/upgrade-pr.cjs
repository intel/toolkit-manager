'use strict';

// The plan is rebuilt from the discovery inputs on every invocation; a saved plan
// is never accepted as authorization to publish.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { spawnSync } = require('node:child_process');
const { makeMatrix } = require('./make-upgrade-matrix.cjs');
const { checkCheckout, verifyReferences, effectiveChecks } = require('./validate-toolkit-config.cjs');
const manifest = require('./toolkit-components.json');
const policy = require('./toolkit-upgrade-policy.json');

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const assert = (condition, message) => { if (!condition) throw new Error(message); };
const key = (component, branch) => JSON.stringify([component, branch]);
const sha = value => crypto.createHash('sha256').update(value).digest('hex');
const pickProposal = p => ({ branch: p.branch, status: p.status, changes: p.changes });

function uniqueResults(results, candidates, name) {
  assert(Array.isArray(results) && results.length === candidates.size,
    `${name} candidate coverage mismatch (got ${Array.isArray(results) ? results.length : 'non-array'}, expected ${candidates.size})`);
  const index = new Map();
  for (const result of results) {
    const id = key(result.component, result.branch);
    assert(!index.has(id) && candidates.has(id), `${name} contains duplicate or unexpected candidate`);
    index.set(id, result);
  }
  return index;
}

function proposedFiles(source, row, proposal) {
  const definition = manifest.components.find(item => item.name === row.component);
  const files = new Map();
  for (const change of proposal.changes) {
    const ref = definition.refs[change.reference];
    assert(ref && ref.file === change.file && policy[row.component].dependencies[change.reference] === change.dependency,
      'Candidate reference mismatch');
    const file = path.join(source, ref.file);
    assert(fs.lstatSync(file).isFile(), 'Candidate reference must be a regular file');
    let text = files.get(ref.file) ?? fs.readFileSync(file, 'utf8');
    const matches = [...text.matchAll(new RegExp(ref.pattern, 'gm'))];
    assert(matches.length === 1 && matches[0][1] === change.currentValue, 'Candidate source drift');
    const match = matches[0];
    const start = match.index + match[0].lastIndexOf(match[1]);
    text = text.slice(0, start) + change.newValue + text.slice(start + match[1].length);
    files.set(ref.file, text);
  }
  return [...files].map(([file, content]) => {
    const entry = spawnSync('git', ['-c', 'core.excludesFile=/dev/null', 'ls-files', '--stage', '--', file],
      { cwd: source, encoding: 'utf8' });
    const match = /^(100644|100755) [a-f0-9]{40} 0\t([^\n]+)\n$/.exec(entry.stdout || '');
    assert(!entry.error && entry.status === 0 && match && match[2] === file, 'Candidate file mode not verified');
    return { file, content, mode: match[1] };
  }).sort((a, b) => a.file.localeCompare(b.file));
}

function codeOwners(source, sourceCommit, files) {
  const candidates = ['.github/CODEOWNERS', 'CODEOWNERS', 'docs/CODEOWNERS'];
  const file = candidates.find(candidate => fs.existsSync(path.join(source, candidate)));
  assert(file, 'No CODEOWNERS file found in the validated source checkout');
  assert(fs.lstatSync(path.join(source, file)).isFile(), 'CODEOWNERS must be a regular file');
  const entry = spawnSync('git', ['-c', 'core.excludesFile=/dev/null', 'ls-files', '--stage', '--', file],
    { cwd: source, encoding: 'utf8' });
  assert(!entry.error && entry.status === 0 && /^(100644|100755) [a-f0-9]{40} 0\t/.test(entry.stdout || ''),
    'CODEOWNERS is not a tracked regular file');
  const contents = spawnSync('git', ['show', `${sourceCommit}:${file}`], { cwd: source, encoding: 'utf8' });
  assert(!contents.error && contents.status === 0, 'Cannot read CODEOWNERS from the validated source commit');

  const rules = contents.stdout.split(/\r?\n/)
    .map(line => line.trim().split(/\s+/))
    .filter(([pattern]) => pattern && !pattern.startsWith('#'))
    .map(([pattern, ...owners]) => {
      assert(!pattern.startsWith('!') && !pattern.includes('\\') && !pattern.endsWith('/'),
        `Unsupported CODEOWNERS pattern: ${pattern}`);
      return { pattern, owners };
    });
  const matches = (pattern, filePath) => {
    if (pattern === '*') return true;
    const anchored = pattern.startsWith('/') || pattern.includes('/');
    const normalized = pattern.replace(/^\/+/, '').replace(/\/+$/, '');
    let glob = '';
    for (let i = 0; i < normalized.length; i++) {
      const char = normalized[i];
      if (char === '*' && normalized[i + 1] === '*') {
        i++;
        if (normalized[i + 1] === '/') {
          glob += '(?:.*/)?';
          i++;
        } else glob += '.*';
      } else if (char === '*') glob += '[^/]*';
      else if (char === '?') glob += '[^/]';
      else if (char === '[') {
        const end = normalized.indexOf(']', i + 1);
        assert(end > i + 1, `Invalid CODEOWNERS pattern: ${pattern}`);
        const range = normalized.slice(i + 1, end);
        glob += `[${range.startsWith('!') ? `^${range.slice(1)}` : range}]`;
        i = end;
      } else glob += char.replace(/[|\\{}()[\]^$+?.]/g, '\\$&');
    }
    const expression = anchored ? new RegExp(`^${glob}(?:$|/.*)$`) :
      new RegExp(`(?:^|/)${glob}(?:$|/.*)$`);
    return expression.test(filePath);
  };
  const owners = new Set();
  for (const filePath of files) {
    let matchingOwners = [];
    for (const rule of rules) if (matches(rule.pattern, filePath)) matchingOwners = rule.owners;
    assert(matchingOwners.length,
      `No eligible CODEOWNERS owner matches changed file: ${filePath}`);
    for (const owner of matchingOwners) owners.add(owner);
  }
  const reviewers = new Set(), teams = new Set();
  for (const owner of owners) {
    const match = /^@([A-Za-z0-9-]+)(?:\/([A-Za-z0-9-]+))?$/.exec(owner);
    assert(match, `Unsupported CODEOWNERS entry: ${owner}`);
    if (match[2]) {
      assert(match[1].toLowerCase() === manifest.repository.split('/')[0].toLowerCase(),
        `CODEOWNERS team belongs to a different organization: ${owner}`);
      teams.add(match[2]);
    } else reviewers.add(match[1]);
  }
  return { reviewers: [...reviewers].sort(), teams: [...teams].sort() };
}

function buildPlan(source, components, logs, matrix, staticReport, artifacts, security) {
  const original = makeMatrix(components, logs);
  const sourceInfo = { repository: manifest.repository, commit: original.sourceCommit, mode: 'upstream' };
  assert(same(matrix.validationSource, sourceInfo) && matrix.repository === original.repository &&
    matrix.sourceCommit === original.sourceCommit, 'Only the exact upstream validation source can authorize PRs');
  checkCheckout(source, original.sourceCommit);
  verifyReferences(source, original);
  assert(Array.isArray(matrix.components) && matrix.components.length === original.components.length, 'Matrix coverage mismatch');
  const candidates = new Map();
  for (const expected of original.components) {
    const matches = matrix.components.filter(row => row.component === expected.component);
    assert(matches.length === 1, 'Duplicate or missing matrix component');
    const row = matches[0];
    assert(same(row.currentReferences, expected.currentReferences) &&
      same(row.proposals.map(pickProposal), expected.proposals.map(pickProposal)),
    `Matrix differs from discovery: ${expected.component}`);
    for (const proposal of row.proposals.filter(p => p.status === 'candidate-unvalidated')) {
      const id = key(row.component, proposal.branch);
      assert(!candidates.has(id) && typeof proposal.branch === 'string' && proposal.branch.length,
        'Duplicate or missing candidate branch');
      candidates.set(id, { row, proposal });
    }
  }
  if (!candidates.size) return [];
  const allowedStatic = ['passed', 'passed-with-known-redis-baseline-failure'];
  assert(allowedStatic.includes(staticReport.status) &&
    staticReport.sourceCommit === original.sourceCommit &&
    staticReport.discoverySourceCommit === original.sourceCommit && same(staticReport.validationSource, sourceInfo),
  'Static gate or provenance failed');
  const baselineChecks = staticReport.baseline?.checks;
  assert(Array.isArray(baselineChecks) && baselineChecks.length &&
    effectiveChecks(baselineChecks, original.sourceCommit) === staticReport.status &&
    staticReport.baseline.status === (staticReport.status === 'passed' ? 'passed' : 'failed'),
  'Static baseline evidence mismatch');
  for (const [report, name] of [[artifacts, 'Artifact']]) {
    assert(report.status === 'passed' && report.discoverySourceCommit === original.sourceCommit &&
      same(report.validationSource, sourceInfo), `${name} gate or provenance failed`);
  }
  assert(['passed', 'blocked-vulnerabilities'].includes(security.status) &&
    security.discoverySourceCommit === original.sourceCommit &&
    same(security.validationSource, sourceInfo), 'Security gate or provenance failed');
  const staticIndex = uniqueResults(staticReport.candidates, candidates, 'Static');
  const artifactIndex = uniqueResults(artifacts.results, candidates, 'Artifact');
  const securityIndex = uniqueResults(security.results, candidates, 'Security');
  assert(security.status === (security.results.some(result => result.status === 'blocked-vulnerabilities') ?
    'blocked-vulnerabilities' : 'passed'), 'Security summary does not match candidate results');
  const repository = logs.filter(entry => entry.report).at(-1).report.repositories[manifest.repository];
  const plans = [];
  for (const [id, { row, proposal }] of candidates) {
    assert(!policy[row.component].blocked && allowedStatic.includes(proposal.staticValidation) &&
      proposal.artifactValidation === 'passed' && allowedStatic.includes(row.validation.static) &&
      row.validation.artifactDigests === 'passed', `Matrix gate failed: ${row.component}`);
    const sr = staticIndex.get(id), ar = artifactIndex.get(id), vr = securityIndex.get(id);
    assert(Array.isArray(sr.checks) && sr.checks.length &&
      effectiveChecks(sr.checks, original.sourceCommit) === proposal.staticValidation &&
      (proposal.staticValidation === 'passed' ? sr.status === 'passed' :
        sr.status === 'failed' && staticReport.status === proposal.staticValidation) &&
      ar.status === 'passed' && Array.isArray(ar.artifacts) && ar.artifacts.length,
      `Missing validation evidence: ${row.component}`);
    const images = ar.artifacts.filter(a => a.type === 'image');
    assert(Array.isArray(vr.images) && vr.images.length === images.length &&
      ['passed', 'blocked-vulnerabilities', 'not-applicable-no-container-images'].includes(vr.status) &&
      proposal.securityValidation === vr.status &&
      (images.length ? vr.status !== 'not-applicable-no-container-images' : vr.status === 'not-applicable-no-container-images'),
    `Security evidence mismatch: ${row.component}`);
    const imageRefs = images.map(a => a.immutableReference);
    assert(new Set(imageRefs).size === images.length && images.every(a =>
      a.platform === 'linux/amd64' && /^[A-Za-z0-9._:/-]+@sha256:[a-f0-9]{64}$/.test(a.immutableReference)) &&
      new Set(vr.images.map(i => i.reference)).size === images.length &&
      vr.images.every(i => imageRefs.includes(i.reference) && Array.isArray(i.findings) &&
        ((i.status === 'passed' && !i.findings.length) ||
         (i.status === 'blocked-vulnerabilities' && i.findings.length > 0))) &&
      (vr.status === 'blocked-vulnerabilities') === vr.images.some(i => i.status === 'blocked-vulnerabilities'),
    `Image scan evidence mismatch: ${row.component}`);
    if (vr.status === 'blocked-vulnerabilities') {
      console.log(`Skipping ${row.component} (${proposal.branch}): blocking image vulnerabilities; inspect the security report.`);
      continue;
    }
    const branches = (repository.branches || []).filter(b => b.branchName === proposal.branch);
    assert(branches.length === 1 && Array.isArray(branches[0].upgrades) &&
      branches[0].upgrades.length === proposal.changes.length, `Renovate branch includes unrelated upgrades: ${row.component}`);
    const expectedUpgrades = proposal.changes.map(c => ({
      file: c.file, dep: c.dependency, current: c.currentValue.split(':').at(-1),
      next: c.newValue.split(':').at(-1), datasource: c.datasource,
    })).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
    const actualUpgrades = branches[0].upgrades.map(u => ({
      file: u.packageFile, dep: u.packageName || u.depName, current: u.currentValue,
      next: u.newValue, datasource: u.datasource,
    })).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
    assert(same(actualUpgrades, expectedUpgrades), `Renovate branch differs from validated changes: ${row.component}`);
    const files = proposedFiles(source, row, proposal);
    const fingerprint = sha(JSON.stringify({ source: original.sourceCommit, component: row.component, changes: proposal.changes, files }));
    const branch = `toolkit-upgrade/${fingerprint.slice(0, 32)}`;
    const changes = proposal.changes.map(c => `- \`${c.file}\`: \`${c.currentValue}\` → \`${c.newValue}\``).join('\n');
    const limitations = [...new Set([...(artifacts.limitations || []), ...(security.limitations || [])])];
    const body = `## Component upgrade: ${row.component}\n\nSource: \`${manifest.repository}@${original.sourceCommit}\` (main)\n\n${changes}\n\n` +
      `Static configuration, artifact verification and image security checks completed for this candidate. ` +
      `Security: ${vr.status}. Evidence and scope are in the Jenkins build artifacts.\n\n` +
      (staticReport.status === 'passed-with-known-redis-baseline-failure' ?
        '**Known baseline failure:** Redis chart Helm lint fails because redis-stack-server is missing from dependency metadata. Redis upgrades are blocked; this candidate was checked with that exception. The baseline is not clean.\n\n' : '') +
      `**Human review required. Deployment, smoke tests, and rollback have NOT been validated. Do not auto-merge.**\n\n` +
      `### Required follow-up validation\n${expectedValidation(row.component).map(item => `- ${item}`).join('\n')}\n\n` +
      `### Gate limitations\n${limitations.map(item => `- ${item}`).join('\n')}\n`;
    plans.push({ component: row.component, branch, sourceCommit: original.sourceCommit,
      title: `Upgrade ${row.component}`, body, files,
      ...codeOwners(source, original.sourceCommit, files.map(file => file.file)) });
  }
  return plans;
}

function expectedValidation(component) {
  return policy[component].requiredValidation;
}

function githubRequest(method, endpoint, data) {
  const token = process.env.RENOVATE_TOKEN;
  assert(typeof token === 'string' && /^[A-Za-z0-9_]+$/.test(token), 'Missing or invalid RENOVATE_TOKEN');
  assert(endpoint.startsWith('/'), 'Invalid API path');
  const escape = s => s.replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\n/g, '\\n');
  const config = `header = "Authorization: Bearer ${token}"\nheader = "Accept: application/vnd.github+json"\n` +
    'header = "X-GitHub-Api-Version: 2022-11-28"\nheader = "Content-Type: application/json"\n' +
    (data === undefined ? '' : `data-binary = "${escape(JSON.stringify(data))}"\n`);
  const authenticatedConfig = config.replace('Authorization: ******', `Authorization: Bearer ${token}`);
  const result = spawnSync('curl', ['--disable', '--config', '-', '--silent', '--show-error',
    '--proto', '=https', '--connect-timeout', '15', '--max-time', '60', '--request', method,
    '--write-out', '\\n%{http_code}', `https://api.github.com${endpoint}`],
  { input: authenticatedConfig, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 });
  assert(!result.error && result.status === 0, 'GitHub API transport failed');
  const split = result.stdout.lastIndexOf('\n');
  const status = Number(result.stdout.slice(split + 1));
  let body;
  try { body = JSON.parse(result.stdout.slice(0, split)); } catch { throw new Error('Invalid GitHub API response'); }
  return { status, body };
}

function requestedReviewers(call, plan, pullNumber) {
  const owners = plan.reviewers || [];
  const teams = plan.teams || [];
  if (!owners.length && !teams.length) return;
  const endpoint = `/repos/${manifest.repository}/pulls/${pullNumber}/requested_reviewers`;
  const current = call('GET', endpoint);
  assert(Array.isArray(current.users) && Array.isArray(current.teams),
    'Invalid GitHub requested-reviewers response');
  const requestedUsers = new Set(current.users.map(user => user.login?.toLowerCase()).filter(Boolean));
  const requestedTeams = new Set(current.teams.map(team => team.slug?.toLowerCase()).filter(Boolean));
  const reviewedUsers = new Set();
  let page = 1;
  while (true) {
    const reviews = call('GET', `/repos/${manifest.repository}/pulls/${pullNumber}/reviews?per_page=100&page=${page}`);
    assert(Array.isArray(reviews), 'Invalid GitHub pull-request reviews response');
    for (const review of reviews) {
      if (review.state && !['PENDING', 'DISMISSED'].includes(review.state.toUpperCase()) &&
          review.user?.login) {
        reviewedUsers.add(review.user.login.toLowerCase());
      }
    }
    if (reviews.length < 100) break;
    page++;
  }
  const missingUsers = owners.filter(owner => !requestedUsers.has(owner.toLowerCase()) &&
    !reviewedUsers.has(owner.toLowerCase()));
  const missingTeams = teams.filter(team => !requestedTeams.has(team.toLowerCase()));
  const missing = [...missingUsers.map(name => ({ name, type: 'user' })),
    ...missingTeams.map(name => ({ name, type: 'team' }))];
  for (let offset = 0; offset < missing.length; offset += 15) {
    const batch = missing.slice(offset, offset + 15);
    call('POST', endpoint, {
      reviewers: batch.filter(item => item.type === 'user').map(item => item.name),
      team_reviewers: batch.filter(item => item.type === 'team').map(item => item.name),
    }, [201]);
  }
  if (missing.length) {
    const verified = call('GET', endpoint);
    assert(Array.isArray(verified.users) && Array.isArray(verified.teams),
      'Invalid GitHub requested-reviewers response');
    const verifiedUsers = new Set(verified.users.map(user => user.login?.toLowerCase()).filter(Boolean));
    const verifiedTeams = new Set(verified.teams.map(team => team.slug?.toLowerCase()).filter(Boolean));
    assert(owners.every(owner => verifiedUsers.has(owner.toLowerCase()) ||
      reviewedUsers.has(owner.toLowerCase())) && teams.every(team => verifiedTeams.has(team.toLowerCase())),
    'CODEOWNERS review request verification failed');
  }
}

function publish(plans, fork, request = githubRequest) {
  assert(/^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$/.test(fork), 'Invalid fork repository');
  const call = (method, endpoint, data, allowed = [200]) => {
    const response = request(method, endpoint, data);
    assert(allowed.includes(response.status), `GitHub ${method} ${endpoint}: HTTP ${response.status}`);
    return response.body;
  };
  if (!plans.length) return [];
  const user = call('GET', '/user');
  const repo = call('GET', `/repos/${fork}`);
  assert(user.login?.toLowerCase() === fork.split('/')[0].toLowerCase() &&
    repo.full_name?.toLowerCase() === fork.toLowerCase() && repo.fork === true &&
    repo.parent?.full_name === manifest.repository && repo.permissions?.push === true,
  'Fork ownership, parent, or write permission not verified');
  const upstream = `/repos/${manifest.repository}`, forkPath = `/repos/${fork}`;
  const verifyBase = commit => {
    const ref = call('GET', `${upstream}/git/ref/heads/main`);
    assert(ref.object?.sha === commit, 'Upstream main changed after validation');
  };
  const published = [];
  for (const plan of plans) {
    verifyBase(plan.sourceCommit);
    const base = call('GET', `${forkPath}/git/commits/${plan.sourceCommit}`);
    assert(base.sha === plan.sourceCommit && /^[a-f0-9]{40}$/.test(base.tree?.sha || ''), 'Fork lacks validated base commit');
    const tree = call('POST', `${forkPath}/git/trees`, {
      base_tree: base.tree.sha,
      tree: plan.files.map(f => ({ path: f.file, mode: f.mode, type: 'blob', content: f.content })),
    }, [201]);
    assert(/^[a-f0-9]{40}$/.test(tree.sha || '') && tree.sha !== base.tree.sha, 'Invalid candidate tree');
    const refPath = `${forkPath}/git/ref/heads/${plan.branch}`;
    const existing = request('GET', refPath);
    let commit;
    if (existing.status === 200) {
      commit = existing.body.object?.sha;
      assert(/^[a-f0-9]{40}$/.test(commit || ''), 'Invalid existing branch');
      const object = call('GET', `${forkPath}/git/commits/${commit}`);
      assert(object.tree?.sha === tree.sha && object.parents?.length === 1 &&
        object.parents[0].sha === plan.sourceCommit, 'Existing branch is not the validated candidate');
    } else {
      assert(existing.status === 404, `Branch lookup failed: HTTP ${existing.status}`);
      const created = call('POST', `${forkPath}/git/commits`, {
        message: plan.title, tree: tree.sha, parents: [plan.sourceCommit],
      }, [201]);
      commit = created.sha;
      assert(/^[a-f0-9]{40}$/.test(commit || ''), 'Invalid created commit');
      verifyBase(plan.sourceCommit);
      call('POST', `${forkPath}/git/refs`, { ref: `refs/heads/${plan.branch}`, sha: commit }, [201]);
    }
    verifyBase(plan.sourceCommit);
    const pulls = call('GET', `${upstream}/pulls?state=open&head=${encodeURIComponent(fork.split('/')[0] + ':' + plan.branch)}&base=main&per_page=100`);
    assert(Array.isArray(pulls) && pulls.length <= 1, 'Ambiguous existing pull requests');
    const pr = pulls.length ? pulls[0] : call('POST', `${upstream}/pulls`, {
      title: plan.title, body: plan.body, head: `${fork.split('/')[0]}:${plan.branch}`, base: 'main', draft: true,
    }, [201]);
    assert(pr.state === 'open' && pr.draft === true &&
      pr.base?.repo?.full_name === manifest.repository && pr.base?.ref === 'main' &&
      pr.head?.repo?.full_name?.toLowerCase() === fork.toLowerCase() && pr.head?.ref === plan.branch &&
      pr.head?.sha === commit && Number.isSafeInteger(pr.number) && pr.number > 0 &&
      pr.html_url === `https://github.com/${manifest.repository}/pull/${pr.number}` &&
      pr.title === plan.title && pr.body === plan.body,
    'Pull request identity verification failed');
    requestedReviewers(call, plan, pr.number);
    published.push(pr.html_url);
  }
  return published;
}

function publishValidated(source, components, logs, matrix, staticReport, artifacts, security, fork, request) {
  const plans = buildPlan(source, components, logs, matrix, staticReport, artifacts, security);
  return publish(plans, fork, request);
}

function runFresh(source, components, logs, output, fork, adapters = {}) {
  const { validate } = require('./validate-toolkit-config.cjs');
  const { verify } = require('./verify-toolkit-artifacts.cjs');
  const { scan } = require('./scan-toolkit-images.cjs');
  const { writeMatrix } = require('./make-upgrade-matrix.cjs');
  assert(!fs.existsSync(output) || fs.readdirSync(output).length === 0, 'Output directory must be empty');
  fs.mkdirSync(output, { recursive: true });
  const write = (name, value) => fs.writeFileSync(path.join(output, name), `${JSON.stringify(value, null, 2)}\n`);
  const matrix = makeMatrix(components, logs);
  const candidateCount = matrix.components.reduce((n, row) =>
    n + row.proposals.filter(p => p.status === 'candidate-unvalidated').length, 0);
  if (!candidateCount) {
    writeMatrix(matrix, path.join(output, 'matrix'));
    return [];
  }
  const staticReport = (adapters.validate || validate)(source, matrix, false);
  write('static.json', staticReport);
  assert(['passed', 'passed-with-known-redis-baseline-failure'].includes(staticReport.status), 'Static gate failed');
  const artifacts = (adapters.verify || verify)(matrix, path.join(output, 'artifacts'));
  write('artifacts.json', artifacts);
  assert(artifacts.status === 'passed', 'Artifact gate failed');
  const scannerVersion = (adapters.scannerVersion || (() => {
    const result = spawnSync('trivy', ['--version'], { encoding: 'utf8', timeout: 30000 });
    assert(!result.error && result.status === 0 && /^Version: 0\.76\./m.test(result.stdout),
      'Trivy 0.76.x is required');
    return result.stdout.trim();
  }))();
  const security = (adapters.scan || scan)(matrix, artifacts, path.join(output, 'image-scans'));
  security.scanner = scannerVersion;
  write('security.json', security);
  writeMatrix(matrix, path.join(output, 'matrix'));
  assert(['passed', 'blocked-vulnerabilities'].includes(security.status), 'Security gate failed');
  const plans = buildPlan(source, components, logs, matrix, staticReport, artifacts, security);
  return publish(plans, fork, adapters.request);
}

module.exports = { buildPlan, publish, githubRequest, publishValidated, runFresh };
if (require.main === module) {
  try {
    if (process.argv[2] === 'publish') {
      assert(process.argv.length === 11,
        'Usage: node ci/upgrade-pr.cjs publish <clean-source> <components.json> <discovery.jsonl> <validated-matrix.json> <static-report.json> <artifact-report.json> <security-report.json> <credential-owned-fork>');
      const [, , , source, componentsFile, logFile, matrixFile, staticFile, artifactFile, securityFile, fork] = process.argv;
      const read = file => JSON.parse(fs.readFileSync(file, 'utf8'));
      const logs = fs.readFileSync(logFile, 'utf8').trim().split(/\r?\n/).map(line => JSON.parse(line));
      const urls = publishValidated(path.resolve(source), read(componentsFile), logs, read(matrixFile),
        read(staticFile), read(artifactFile), read(securityFile), fork);
      for (const url of urls) console.log(`Verified draft PR: ${url}`);
      if (!urls.length) console.log('No complete eligible candidates; no PRs created.');
      return;
    }
    assert(process.argv.length === 7 && process.argv[2] === 'run',
      'Usage: node ci/upgrade-pr.cjs run <clean-source> <components.json> <discovery.jsonl> <empty-output-directory>');
    const [, source, componentsFile, logFile, output] = process.argv.slice(2);
    const read = file => JSON.parse(fs.readFileSync(file, 'utf8'));
    const logs = fs.readFileSync(logFile, 'utf8').trim().split(/\r?\n/).map(line => JSON.parse(line));
    assert(process.env.UPGRADE_PR_FORK, 'UPGRADE_PR_FORK must name the credential-owned fork');
    const urls = runFresh(path.resolve(source), read(componentsFile), logs, path.resolve(output), process.env.UPGRADE_PR_FORK);
    for (const url of urls) console.log(`Verified PR: ${url}`);
    if (!urls.length) console.log('No complete eligible candidates; no PRs created.');
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
