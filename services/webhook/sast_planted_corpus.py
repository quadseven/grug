"""The planted SAST fixtures, as shipped data rather than test code.

Both `tests/test_sast_rules.py` (which asserts the ruleset catches each
fixture) and `sast_candidate_counts.py` / `guard_sast_counts.py` (which
measure the same corpus inside the deployed consumer image) read this one
mapping. The image build excludes every `tests` directory
(`services/.dockerignore`), so fixtures that lived only in the rules test
made the Guard measurement fail with `FileNotFoundError` on a built digest.
Keeping the data here, outside `tests/`, puts it in the image and leaves
only test code in `tests/`.
"""

from __future__ import annotations

PLANTED: dict[str, tuple[str, str]] = {
    "python-sql-injection": (
        "api/query.py",
        "def lookup(cursor, user_id):\n"
        '    cursor.execute("SELECT * FROM users WHERE id=" + user_id)\n',
    ),
    "python-command-injection": (
        "api/runner.py",
        "import os\n"
        "def run(user_input):\n"
        '    os.system("echo " + user_input)\n',
    ),
    "workflow-injection": (
        ".github/workflows/x.yml",
        "name: x\n"
        "on: [issues]\n"
        "jobs:\n"
        "  a:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo \"${{ github.event.issue.title }}\"\n",
    ),
    "ansible-tls-disabled": (
        "ansible/roles/x/tasks/main.yml",
        "- name: fetch\n"
        "  ansible.builtin.uri:\n"
        "    url: https://example.invalid\n"
        "    validate_certs: no\n",
    ),
    "ansible-shell-interpolation": (
        "ansible/roles/x/tasks/run.yml",
        "- name: run\n"
        "  ansible.builtin.shell: rm -rf {{ target_dir }}\n",
    ),
    "swift-hardcoded-credential": (
        "Sources/AuthService.swift",
        "struct AuthService {\n"
        '    let apiKey = "sk_live_abcdef1234567890"\n'
        "}\n",
    ),
    "swift-weak-crypto": (
        "Sources/Hasher.swift",
        "import CryptoKit\n"
        "func hashPassword(_ password: String) -> Insecure.MD5Digest {\n"
        "    return Insecure.MD5.hash(data: Data(password.utf8))\n"
        "}\n",
    ),
    "swift-cleartext-secret-log": (
        "Sources/Session.swift",
        "func debugLog(sessionToken: String) {\n"
        '    print("session token is \\(sessionToken)")\n'
        "}\n",
    ),
    "swift-unsafe-deserialization": (
        "Sources/Cache.swift",
        "func loadCache(data: Data) -> Any? {\n"
        "    return NSKeyedUnarchiver.unarchiveObject(with: data)\n"
        "}\n",
    ),
    "swift-command-injection": (
        "Sources/Runner.swift",
        "func run(userInput: String) {\n"
        "    let task = Process()\n"
        '    task.launchPath = "/bin/sh"\n'
        '    task.arguments = ["-c", "echo " + userInput]\n'
        "    task.launch()\n"
        "}\n",
    ),
    "swift-path-traversal": (
        "Sources/Files.swift",
        "func readFile(name: String) -> Data? {\n"
        '    return FileManager.default.contents(atPath: "/var/data/" + name)\n'
        "}\n",
    ),
}
