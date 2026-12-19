import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent
PRE_COMMIT_DISABLED = {"generate_pre_commit": False}


class GeneratorTests(unittest.TestCase):
    def clean_role(self, fixture):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        source = FIXTURES / fixture
        role = Path(directory.name) / fixture
        for name in (
            "meta/main.yml",
            "meta/preferences.yml",
            "defaults/main.yml",
            "requirements.yml",
            "molecule/default/converge.yml",
            "molecule/default/prepare.yml",
            "molecule/default/verify.yml",
        ):
            if (source / name).is_file():
                destination = role / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, destination)
        return role

    def generate(self, role, **settings):
        existing_yaml = set(role.rglob("*.yml")) | set(role.rglob("*.yaml"))
        settings = {
            **PRE_COMMIT_DISABLED,
            "role_path": str(role),
            "ansible_python_interpreter": sys.executable,
            **settings,
        }
        result = subprocess.run(
            [
                "ansible-playbook",
                str(ROOT / "generate.yml"),
                "-i", "localhost,",
                "-c", "local",
                "--extra-vars",
                json.dumps(settings),
            ],
            cwd=role,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        generated_yaml = (set(role.rglob("*.yml")) | set(role.rglob("*.yaml"))) - existing_yaml
        if generated_yaml:
            lint = subprocess.run(
                ["yamllint", "--strict", "-c", str(ROOT / ".yamllint"), *sorted(generated_yaml)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        return result.stdout

    def test_fixtures(self):
        for fixture in sorted(FIXTURES.glob("ansible-role-*")):
            with self.subTest(fixture=fixture.name):
                role = self.clean_role(fixture.name)
                self.generate(role)
                for path in (
                    "README.md",
                    "molecule/default/molecule.yml",
                    ".github/workflows/molecule.yml",
                    ".github/workflows/requirements2png.yml",
                ):
                    self.assertTrue((role / path).is_file(), path)
                for path in (".gitlab-ci.yml", ".pre-commit-config.yaml", ".github/FUNDING.yml"):
                    self.assertFalse((role / path).exists(), path)

                workflow = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
                job = workflow["jobs"]["molecule"]
                matrix = job["strategy"]["matrix"]["distro"]
                self.assertIn({"image": "docker-molecule-images", "tag": "debian13"}, matrix)
                self.assertEqual(job["steps"][0]["with"]["path"], fixture.name)
                if fixture.name == "ansible-role-default":
                    self.assertRegex(self.generate(role), r"changed=0\s+unreachable=0\s+failed=0")
                if fixture.name == "ansible-role-preferences":
                    env = next(step["env"] for step in job["steps"] if step["name"] == "Test with molecule")
                    self.assertEqual(env["VAULT_LICENCE"], "${{ secrets.VAULT_LICENSE }}")
                    self.assertEqual(env["someTHING"], "${{ secrets.MY_VAR }}")
                    molecule = yaml.safe_load((role / "molecule/default/molecule.yml").read_text())
                    self.assertNotIn("env", molecule["provisioner"])

    def test_contributor_docs_match_the_generated_ci(self):
        role = self.clean_role("ansible-role-default")
        self.generate(role)
        workflow = (role / ".github/workflows/molecule.yml").read_text()
        ansible_major = re.search(r'"ansible==(\d+)\.', workflow).group(1)

        security = (role / "SECURITY.md").read_text()
        self.assertRegex(security, rf"\| {ansible_major} +\| :white_check_mark: +\|")
        self.assertNotIn("Tell them where to go", security)
        self.assertIn("(#reporting-a-vulnerability)", security)

        contributing = (role / "CONTRIBUTING.md").read_text()
        self.assertIn("pip install molecule molecule-plugins[docker] ansible-lint docker", contributing)
        self.assertIn("image=docker-molecule-images tag=debian13 molecule test", contributing)
        for stale in ("Travis", "centos", "help.github.com", "services.github.com"):
            self.assertNotIn(stale, contributing)

        bug_report = (role / ".github/ISSUE_TEMPLATE/bug_report.md").read_text()
        self.assertNotIn("CentOS 7", bug_report)

    def test_generated_ci_pins_its_tools(self):
        role = self.clean_role("ansible-role-default")
        self.generate(role, generate_gitlab_ci="yes")
        github = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
        gitlab = yaml.safe_load((role / ".gitlab-ci.yml").read_text())
        github_install = next(
            line for step in github["jobs"]["molecule"]["steps"]
            for line in step.get("run", "").splitlines() if line.strip().startswith("pip3 install")
        )
        gitlab_install = next(line for line in gitlab["molecule"]["script"] if line.startswith("pip3 install"))
        self.assertEqual(gitlab_install.split()[2:], github_install.split()[2:])

        requirements2png = (role / ".github/workflows/requirements2png.yml").read_text()
        self.assertRegex(requirements2png, r"uses: ad-m/github-push-action@[0-9a-f]{40}  # v\d")

    def test_gitlab_and_github_share_platform_matrix_with_gitlab_overrides(self):
        role = self.clean_role("ansible-role-default")
        self.generate(
            role,
            generate_gitlab_ci="yes",
            platforms=[{"name": "Debian", "versions": ["trixie"]}],
            molecule_matrix_include=[{"tag": "debian13"}, {"tag": "extra"}],
        )
        github = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
        gitlab = yaml.safe_load((role / ".gitlab-ci.yml").read_text())
        expected = [{"image": "docker-molecule-images", "tag": "debian13"}]
        self.assertEqual(github["jobs"]["molecule"]["strategy"]["matrix"]["distro"], expected)
        self.assertEqual(
            gitlab["molecule"]["parallel"]["matrix"],
            expected + [{"image": "docker-molecule-images", "tag": "extra"}],
        )

    def test_overlapping_platforms_produce_each_image_and_tag_once(self):
        role = self.clean_role("ansible-role-default")
        self.generate(
            role,
            generate_gitlab_ci="yes",
            platforms=[{"name": "EL", "versions": ["9"]}, {"name": "AlmaLinux", "versions": ["9"]}],
        )
        github = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
        gitlab = yaml.safe_load((role / ".gitlab-ci.yml").read_text())
        expected = [
            {"image": "docker-molecule-images", "tag": "rockylinux9"},
            {"image": "docker-molecule-images", "tag": "almalinux9"},
        ]
        self.assertEqual(github["jobs"]["molecule"]["strategy"]["matrix"]["distro"], expected)
        self.assertEqual(gitlab["molecule"]["parallel"]["matrix"], expected)

    def test_every_mapped_platform_has_a_docs_url_and_versions(self):
        mappings = yaml.safe_load((ROOT / "vars/main.yml").read_text())
        for name in mappings["platform_image_mapping"]:
            with self.subTest(platform=name):
                self.assertIn(name.lower(), mappings["image_docker_hub_url_mapping"])
                self.assertIn("all", mappings["distribution_version_mapping"].get(name, {}))

    def test_rocky_and_alias_platforms_generate(self):
        role = self.clean_role("ansible-role-default")
        self.generate(
            role,
            platforms=[
                {"name": "Rocky", "versions": ["9"]},
                {"name": "Rockylinux", "versions": ["10"]},
                {"name": "Almalinux", "versions": ["8"]},
            ],
        )
        workflow = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
        self.assertEqual(
            workflow["jobs"]["molecule"]["strategy"]["matrix"]["distro"],
            [
                {"image": "docker-molecule-images", "tag": "rockylinux9"},
                {"image": "docker-molecule-images", "tag": "rockylinux10"},
                {"image": "docker-molecule-images", "tag": "almalinux8"},
            ],
        )
        self.assertIn(
            "|[Rocky](https://hub.docker.com/r/buluma/docker-molecule-images)|9|",
            (role / "README.md").read_text(),
        )

    def test_generated_files_end_with_one_newline(self):
        # Generated roles run pre-commit's end-of-file-fixer, which rejects
        # files that end without a newline or with blank lines.
        for sponsored in (False, True):
            with self.subTest(sponsored_message=sponsored):
                role = self.clean_role("ansible-role-default")
                inputs = {path for path in role.rglob("*") if path.is_file()}
                self.generate(role, sponsored_message=sponsored)
                for path in sorted({path for path in role.rglob("*") if path.is_file()} - inputs):
                    text = path.read_bytes()
                    if b"\0" in text or not text:
                        continue
                    relative = path.relative_to(role)
                    self.assertTrue(text.endswith(b"\n"), relative)
                    self.assertFalse(text.endswith(b"\n\n"), relative)

    def test_trailing_slash_in_role_path_keeps_role_name(self):
        role = self.clean_role("ansible-role-default")
        self.generate(role, role_path=f"{role}/")
        workflow = yaml.safe_load((role / ".github/workflows/molecule.yml").read_text())
        self.assertEqual(workflow["jobs"]["molecule"]["steps"][0]["with"]["path"], role.name)

    def test_requirements_workflow_can_be_generated_on_its_own(self):
        role = self.clean_role("ansible-role-minimal")
        self.generate(
            role,
            generate_github_settings="no",
            generate_github_action_molecule=False,
            generate_github_action_galaxy=False,
            generate_github_action_todo=False,
            generate_github_issue_template=False,
            generate_github_feature_template=False,
        )
        workflows = role / ".github/workflows"
        self.assertEqual({file.name for file in workflows.iterdir()}, {"requirements2png.yml"})

    def test_release_drafter_template_skips_bot_branch_pushes(self):
        # On bot branch pushes Release Drafter retargets the real draft release
        # at the bot branch; pull_request runs still cover the autolabeler.
        import jinja2

        environment = jinja2.Environment()
        environment.filters["comment"] = lambda text: "# " + text
        source = (ROOT / "templates/release_drafter.yml.j2").read_text()
        workflow = yaml.safe_load(environment.from_string(source).render(ansible_managed="Ansible managed"))
        # PyYAML reads the bare "on" key as True.
        branches = workflow[True]["push"]["branches"]
        self.assertFalse([branch for branch in branches if branch.startswith(("dependabot/", "renovate/"))])
        self.assertIn("main", branches)
