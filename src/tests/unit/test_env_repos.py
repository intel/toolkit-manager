# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

# A run reads ext/ code only from the repos env/<env>/.solutions.yaml names, and init
# moves an env recorded against a repo the manifests now clone under a new ext/ name.

import pathlib
import subprocess

import pytest
import yaml
from ansible_render import render

ROOT = pathlib.Path(__file__).resolve().parents[3]
_PREFLIGHT = yaml.safe_load((ROOT / "playbooks/includes/preflight.yaml").read_text())


def sh(tmp_path, body):
    script = (f'source "{ROOT}/toolkit_manager.sh"; EXT_DIR="{tmp_path}/ext"; ENV_ROOT="{tmp_path}/env"; '
              f'REPOS_DIR="{tmp_path}/repos"; REPOS_GLOB="$REPOS_DIR/repos.*.yaml"; '
              f'ENV_NAME=e; ENV_DIR="$ENV_ROOT/e"; {body}')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def clone(tmp_path, dest, layer):
    repo = tmp_path / "ext" / dest
    (repo / "roles").mkdir(parents=True)
    (repo / "components.yaml").write_text(f"layers: [{{name: {layer}}}]\ncomponents: [{{name: c_{dest}, layer: {layer}}}]\n")
    return repo


def setup(tmp_path, recorded, clones):
    """Clones (dest -> layer) under ext/; a record naming `recorded` (layer -> repo)."""
    for dest, layer in clones.items():
        clone(tmp_path, dest, layer)
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/repos.chatbot.yaml").write_text(
        "repos:\n  - {layer: inference, url: u, dest: inference-toolkit}\n"
        "  - {layer: chatbot, url: u, dest: chatbot-toolkit}\n")
    env = tmp_path / "env/e"
    env.mkdir(parents=True)
    rows = "".join(f"  - {{name: {n}, repo: {r}, seeded_by: chatbot}}\n" for n, r in recorded.items())
    (env / ".solutions.yaml").write_text(f"schema: 2\nlayers:\n{rows}")


def test_roles_and_registry_come_only_from_recorded_repos(tmp_path):
    setup(tmp_path, {"inference": "inference-toolkit", "chatbot": "chatbot-toolkit"},
          {"inference-toolkit": "inference", "chatbot-toolkit": "chatbot", "enterprise.ai-erag": "chatbot", "other": "x"})
    r = sh(tmp_path, 'ensure_repos chatbot; echo "$ANSIBLE_ROLES_PATH"; echo "$ENV_REPOS"; '
                     "_merged_components | yq -r '.components[].name' | grep '^c_'")
    assert r.returncode == 0, r.stderr
    roles, repos, *names = r.stdout.splitlines()
    assert roles.split(":")[1:] == [f"{tmp_path}/ext/chatbot-toolkit/roles", f"{tmp_path}/ext/inference-toolkit/roles"]
    assert repos == "inference-toolkit,chatbot-toolkit"
    assert names == ["c_chatbot-toolkit", "c_inference-toolkit"]


def test_env_repos_unset_reads_every_clone(tmp_path):
    # show and direct playbook runs never call ensure_repos.
    setup(tmp_path, {}, {"inference-toolkit": "inference", "other": "x"})
    r = sh(tmp_path, "_merged_components | yq -r '.components[].name' | grep '^c_'")
    assert r.stdout.split() == ["c_inference-toolkit", "c_other"]


def test_a_run_without_a_record_reads_no_clone(tmp_path):
    setup(tmp_path, {}, {"inference-toolkit": "inference", "other": "x"})
    (tmp_path / "env/e/.solutions.yaml").unlink()
    r = sh(tmp_path, "ensure_repos inference; _merged_components | yq -r '.components[].name' | grep -c '^c_' || true")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["0"]


def test_record_on_a_moved_repo_names_the_init_that_fixes_it(tmp_path):
    setup(tmp_path, {"inference": "inference-toolkit", "chatbot": "enterprise.ai-erag"},
          {"inference-toolkit": "inference", "enterprise.ai-erag": "chatbot"})
    r = sh(tmp_path, "ensure_repos inference")
    assert r.returncode == 1
    assert "ext/enterprise.ai-erag for layer 'chatbot', but this release clones it into ext/chatbot-toolkit" in r.stderr
    assert "init chatbot --upgrade --env e" in r.stderr


def test_missing_repo_names_the_layer_that_seeded_it(tmp_path):
    setup(tmp_path, {"inference": "inference-toolkit", "chatbot": "chatbot-toolkit"}, {"inference-toolkit": "inference"})
    (tmp_path / "repos/repos.inference.yaml").write_text("repos:\n  - {layer: inference, url: u, dest: inference-toolkit}\n")
    r = sh(tmp_path, "ensure_repos inference")
    assert r.returncode == 1 and "init chatbot --env e" in r.stderr


@pytest.fixture
def moved_env(tmp_path):
    """An env provisioned from ext/old-name, whose manifest now clones the same commit into ext/new-name."""
    src = tmp_path / "src"
    (src / "roles").mkdir(parents=True)
    (src / "roles/.keep").touch()  # git drops an empty roles/, and init re-clones without one
    (src / "components.yaml").write_text("layers: [{name: tk}]\ncomponents: []\n")
    (src / "config.yaml").write_text("x: 1\n")
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-qm", "init"], check=True)
    sha = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/repos.tk.yaml").write_text(f"repos:\n  - {{layer: tk, url: '{src}', dest: new-name, rev: {sha}}}\n")
    env = tmp_path / "env/e"
    (env / "inventory").mkdir(parents=True)
    (env / ".solutions.yaml").write_text(
        f"schema: 2\ninited: [tk]\nlayers:\n  - {{name: tk, config: config.tk.yaml, seeded_from: config.yaml, "
        f"repo: old-name, url: '{src}', rev: {sha}, seeded_by: tk}}\n")
    (env / "config.tk.yaml").write_text('dir: "{{ playbook_dir }}/../ext/old-name/deployment"\n')
    (tmp_path / "env/other").mkdir()
    (tmp_path / "env/other/config.tk.yaml").write_text('dir: "ext/old-name/x"\n')
    return tmp_path


@pytest.mark.parametrize("upgrade", ["false", "true"])
def test_init_moves_the_record_and_repoints_only_this_envs_configs(moved_env, upgrade):
    r = sh(moved_env, f"INIT_LAYER=tk INIT_FLAVOUR= INIT_UPGRADE={upgrade}; init")
    assert r.returncode == 0, r.stdout + r.stderr
    sol = yaml.safe_load((moved_env / "env/e/.solutions.yaml").read_text())
    assert sol["layers"][0]["repo"] == "new-name"
    assert (moved_env / "env/e/config.tk.yaml").read_text() == 'dir: "{{ playbook_dir }}/../ext/new-name/deployment"\n'
    assert (moved_env / "env/other/config.tk.yaml").read_text() == 'dir: "ext/old-name/x"\n'
    assert "repointed: env/e/config.tk.yaml  ext/old-name/ → ext/new-name/" in r.stdout


def test_a_failed_repoint_keeps_the_old_record_so_init_retries(moved_env):
    fail = 'sed() { [[ "$*" == *ext/old-name* ]] && return 1; command sed "$@"; }; '
    r = sh(moved_env, fail + "INIT_LAYER=tk INIT_FLAVOUR= INIT_UPGRADE=true; init")
    assert r.returncode != 0
    assert yaml.safe_load((moved_env / "env/e/.solutions.yaml").read_text())["layers"][0]["repo"] == "old-name"
    r = sh(moved_env, "INIT_LAYER=tk INIT_FLAVOUR= INIT_UPGRADE=true; init")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ext/new-name/deployment" in (moved_env / "env/e/config.tk.yaml").read_text()


@pytest.mark.parametrize("env_repos, want", [
    (None, ["/pb/../ext"]),
    ("inference-toolkit,chatbot-toolkit", ["/pb/../ext/inference-toolkit", "/pb/../ext/chatbot-toolkit"]),
    ("", []),  # a record with no ext/ repo: the find is skipped
])
def test_preflight_reads_only_the_env_repos(env_repos, want):
    task = next(t for t in _PREFLIGHT if t["name"] == "Preflight - Discover ext component manifests")
    variables = {"playbook_dir": "/pb"} if env_repos is None else {"playbook_dir": "/pb", "_env_repos": env_repos}
    roots = render(task["vars"]["_preflight_ext_roots"], variables)
    assert (roots if isinstance(roots, list) else yaml.safe_load(roots)) == want


def test_unprovisioned_layer_says_init_not_unknown(tmp_path):
    """Its repo is outside the env's scope, so the registry can't name it; the manifest can."""
    setup(tmp_path, {"inference": "inference-toolkit"}, {"inference-toolkit": "inference", "agent-toolkit": "agent-toolkit"})
    (tmp_path / "repos/repos.agent-toolkit.yaml").write_text("repos:\n  - {layer: agent-toolkit, url: u, dest: agent-toolkit}\n")
    r = sh(tmp_path, "main validate agent-toolkit --env e")
    assert r.returncode == 1
    assert "not provisioned for layer 'agent-toolkit'. Run:  ./toolkit_manager.sh init agent-toolkit --env e" in r.stderr
