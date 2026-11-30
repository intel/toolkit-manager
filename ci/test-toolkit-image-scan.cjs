'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { evaluate, scan, scannerEnvironment, executeScan } = require('./scan-toolkit-images.cjs');

const reference = `registry.example/image@sha256:${'a'.repeat(64)}`;
const raw = {
  SchemaVersion: 2, ArtifactName: reference, ArtifactType: 'container_image',
  Results: [{ Target: 'image', Vulnerabilities: [
    { Severity: 'LOW', VulnerabilityID: 'LOW-test' },
    { Severity: 'HIGH', VulnerabilityID: 'HIGH-unfixed', PkgName: 'test', InstalledVersion: '1' },
    { Severity: 'CRITICAL', VulnerabilityID: 'CRITICAL-fixed', FixedVersion: '2' },
  ] }],
};
assert.equal(evaluate(raw, reference).status, 'blocked-vulnerabilities');
assert.equal(evaluate(raw, reference).findings.length, 2);
assert.equal(evaluate(raw, reference).findings[0].fixedVersion, null);
assert.equal(evaluate({ ...raw, Results: [] }, reference).status, 'passed');
assert.throws(() => evaluate({ ...raw, Results: undefined }, reference), /incomplete/);
assert.throws(() => evaluate({ ...raw, ArtifactName: 'other' }, reference), /identity/);
const matrix = {
  sourceCommit: 'b'.repeat(40), validationSource: { commit: 'c'.repeat(40) },
  components: [{
    component: 'Flowise', validation: {}, proposals: [{
      status: 'candidate-unvalidated', branch: 'test/flowise', artifactValidation: 'passed',
    }],
  }, {
    component: 'yq installer utility', validation: {}, proposals: [{
      status: 'candidate-unvalidated', branch: 'test/yq', artifactValidation: 'passed',
    }],
  }],
};
const artifacts = {
  status: 'passed', discoverySourceCommit: matrix.sourceCommit, validationSource: matrix.validationSource,
  results: [
    { component: 'Flowise', branch: 'test/flowise', status: 'passed', artifacts: [{ type: 'image', immutableReference: reference, platform: 'linux/amd64' }] },
    { component: 'yq installer utility', branch: 'test/yq', status: 'passed', artifacts: [{ type: 'binary-metadata' }] },
  ],
};
const dir = fs.mkdtempSync(path.join(process.cwd(), '.toolkit-scan-test-'));
const originalTmpdir = process.env.TMPDIR;
process.env.TMPDIR = dir;
try {
  const inherited = {
    HOME: '/proc/inaccessible-home', XDG_CACHE_HOME: '/proc/inaccessible-cache',
    XDG_CONFIG_HOME: '/proc/inaccessible-config', XDG_DATA_HOME: '/proc/inaccessible-data',
    TMPDIR: '/proc/inaccessible-tmp', PATH: process.env.PATH,
    HTTPS_PROXY: 'http://example.test:912', SSL_CERT_FILE: '/approved/ca.pem',
    TRIVY_MODULE_DIR: '/home/ubuntu/.trivy/modules', TRIVY_IGNORE_STATUS: 'affected',
    TRIVY_IGNORE_UNFIXED: 'true', TRIVY_CONFIG: '/proc/unreadable',
  };
  const env = scannerEnvironment(dir, inherited);
  for (const key of ['HOME', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'TMPDIR']) {
    assert(env[key].startsWith(dir + path.sep));
    assert(fs.statSync(env[key]).isDirectory());
  }
  assert(!Object.keys(env).some(key => key.startsWith('TRIVY_')));
  assert.equal(env.HTTPS_PROXY, inherited.HTTPS_PROXY);
  assert.equal(env.SSL_CERT_FILE, inherited.SSL_CERT_FILE);
  const output = path.join(dir, 'test-image.json');
  const ignorefile = path.join(dir, 'empty-ignorefile');
  const executed = executeScan(reference, output, path.join(dir, 'cache'), ignorefile, (name, args, options) => {
    assert.equal(name, 'trivy');
    assert.equal(args[args.indexOf('--module-dir') + 1], path.join(dir, 'modules'));
    assert(args.includes('--no-progress'));
    assert(args.includes('--ignore-unfixed=false'));
    assert.equal(args[args.indexOf('--severity') + 1], 'HIGH,CRITICAL');
    assert.equal(args[args.indexOf('--ignorefile') + 1], ignorefile);
    assert(!Object.keys(options.env).some(key => key.startsWith('TRIVY_')));
    fs.writeFileSync(output, JSON.stringify(raw));
    return { status: 0 };
  });
  assert.equal(executed.ArtifactName, reference);
  const report = scan(structuredClone(matrix), artifacts, dir, (ref, output, cache, ignorefile) => {
    assert.equal(fs.readFileSync(ignorefile, 'utf8'), '');
    assert.equal(ref, reference);
    return raw;
  });
  assert.equal(report.status, 'blocked-vulnerabilities');
  assert.equal(report.results[0].status, 'blocked-vulnerabilities');
  assert.equal(report.results[1].status, 'not-applicable-no-container-images');
  const failed = scan(structuredClone(matrix), artifacts, dir, () => { throw new Error('DB unavailable'); });
  assert.equal(failed.status, 'failed');
  assert.equal(failed.results[0].status, 'failed');
  assert.equal(failed.results[0].images[0].error, 'DB unavailable');
  assert.equal(scan(structuredClone(matrix), artifacts, dir, () => ({ ...raw, Results: [] })).status, 'passed');
  const secondReference = `registry.example/other@sha256:${'b'.repeat(64)}`;
  const mixedMatrix = structuredClone(matrix);
  mixedMatrix.components[1].proposals[0].branch = 'test/other';
  const mixedArtifacts = structuredClone(artifacts);
  mixedArtifacts.results[1] = {
    component: 'yq installer utility', branch: 'test/other', status: 'passed',
    artifacts: [{ type: 'image', immutableReference: secondReference, platform: 'linux/amd64' }],
  };
  const mixed = scan(structuredClone(mixedMatrix), mixedArtifacts, dir, ref =>
    ref === reference ? raw : { ...raw, ArtifactName: ref, Results: [] });
  assert.equal(mixed.status, 'blocked-vulnerabilities');
  assert.deepEqual(mixed.results.map(result => result.status), ['blocked-vulnerabilities', 'passed']);
  const allBlocked = scan(structuredClone(mixedMatrix), mixedArtifacts, dir, ref => ({ ...raw, ArtifactName: ref }));
  assert.equal(allBlocked.status, 'blocked-vulnerabilities');
  assert.deepEqual(allBlocked.results.map(result => result.status), ['blocked-vulnerabilities', 'blocked-vulnerabilities']);
  const mixedFailure = scan(structuredClone(mixedMatrix), mixedArtifacts, dir, ref => {
    if (ref === secondReference) throw new Error('DB unavailable');
    return raw;
  });
  assert.equal(mixedFailure.status, 'failed');
  assert.deepEqual(mixedFailure.results.map(result => result.status), ['blocked-vulnerabilities', 'failed']);
  const missingEvidence = structuredClone(mixedArtifacts);
  missingEvidence.results.pop();
  assert.equal(scan(structuredClone(mixedMatrix), missingEvidence, dir, () => raw).status, 'failed');
  const invalidScan = scan(structuredClone(mixedMatrix), mixedArtifacts, dir, ref =>
    ref === reference ? raw : { ...raw, ArtifactName: ref, Results: undefined });
  assert.equal(invalidScan.status, 'failed');
  assert.match(invalidScan.results[1].images[0].error, /incomplete/);
  const noImagesMatrix = structuredClone(matrix);
  noImagesMatrix.components[0].proposals = [];
  assert.equal(scan(noImagesMatrix, artifacts, dir, () => { throw new Error('must not scan'); }).status, 'passed');
  const emptyMatrix = structuredClone(matrix);
  emptyMatrix.components.forEach(row => { row.proposals = []; });
  const empty = scan(emptyMatrix, artifacts, dir, () => { throw new Error('must not scan'); });
  assert.equal(empty.status, 'failed');
  assert.deepEqual(empty.results, []);
  assert.throws(() => scan(matrix, { ...artifacts, status: 'failed' }, dir), /Passing artifact/);
  assert.throws(() => scan(matrix, { ...artifacts, discoverySourceCommit: 'd'.repeat(40) }, dir), /provenance/);

  const bin = path.join(dir, 'bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'trivy'), `#!${process.execPath}
const fs = require('node:fs');
if (process.argv[2] === '--version') {
  console.log('Version: 0.76.0');
} else if (process.env.FAKE_SCAN_FAILURE === '1') {
  console.error('DB unavailable');
  process.exitCode = 1;
} else {
  const reference = process.argv.at(-1);
  const report = ${JSON.stringify(raw)};
  report.ArtifactName = reference;
  if (process.env.FAKE_SCAN_MIXED === '1' && reference === ${JSON.stringify(secondReference)}) report.Results = [];
  fs.writeFileSync(process.argv[process.argv.indexOf('--output') + 1], JSON.stringify(report));
}
`, { mode: 0o755 });
  const cliMatrix = structuredClone(mixedMatrix);
  for (const row of cliMatrix.components) {
    row.currentReferences = [];
    row.requiredValidation = [];
    row.proposals.forEach(proposal => { proposal.changes = []; });
  }
  const matrixFile = path.join(dir, 'matrix.json');
  const artifactsFile = path.join(dir, 'artifacts.json');
  const summaryFile = path.join(dir, 'summary.json');
  fs.writeFileSync(matrixFile, JSON.stringify(cliMatrix));
  fs.writeFileSync(artifactsFile, JSON.stringify(mixedArtifacts));
  const runCli = (failure, mixed = '0') => spawnSync(process.execPath, [
    path.join(__dirname, 'scan-toolkit-images.cjs'), matrixFile, artifactsFile,
    path.join(dir, 'matrix-output'), summaryFile, path.join(dir, 'reports'),
  ], { encoding: 'utf8', env: { ...process.env, PATH: `${bin}${path.delimiter}${process.env.PATH}`, FAKE_SCAN_FAILURE: failure, FAKE_SCAN_MIXED: mixed } });
  const blockedCli = runCli('0');
  assert.equal(blockedCli.status, 0, blockedCli.stderr);
  assert.equal(JSON.parse(fs.readFileSync(summaryFile, 'utf8')).status, 'blocked-vulnerabilities');
  assert.match(blockedCli.stdout, /Skipped: candidate blocked by image vulnerabilities/);
  assert.match(blockedCli.stdout, /Image vulnerability scan status: blocked-vulnerabilities/);
  const mixedCli = runCli('0', '1');
  assert.equal(mixedCli.status, 0, mixedCli.stderr);
  assert.deepEqual(JSON.parse(fs.readFileSync(summaryFile, 'utf8')).results.map(result => result.status),
    ['blocked-vulnerabilities', 'passed']);
  assert.equal((mixedCli.stdout.match(/Skipped: candidate blocked by image vulnerabilities/g) || []).length, 1);
  const failedCli = runCli('1');
  assert.equal(failedCli.status, 1);
  assert.equal(JSON.parse(fs.readFileSync(summaryFile, 'utf8')).status, 'failed');
  assert.match(failedCli.stdout, /DB unavailable/);
  assert.match(failedCli.stderr, /Image vulnerability gate failed/);
  fs.writeFileSync(matrixFile, JSON.stringify({ ...cliMatrix, components: cliMatrix.components.map(row => ({ ...row, proposals: [] })) }));
  const emptyCli = runCli('0');
  assert.equal(emptyCli.status, 1);
  assert.equal(JSON.parse(fs.readFileSync(summaryFile, 'utf8')).status, 'failed');
  assert.match(emptyCli.stderr, /Image vulnerability gate failed/);
} finally {
  if (originalTmpdir === undefined) delete process.env.TMPDIR;
  else process.env.TMPDIR = originalTmpdir;
  fs.rmSync(dir, { recursive: true, force: true });
}
console.log('Image vulnerability severity, provenance, aggregate status, skipped candidates and CLI tests passed');
