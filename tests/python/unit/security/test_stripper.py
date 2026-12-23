from aja.security.stripper import CommandStripper


def test_stripper():
    cases = [
        ("DEBUG=true sudo timeout 10s npm install", "npm", {"DEBUG": "true"}, ["sudo", "timeout"]),
        ("nice -n 19 python script.py", "python", {}, ["nice"]),
        ("env VAR=val stdbuf -oL /usr/bin/gcc main.c", "/usr/bin/gcc", {"VAR": "val"}, ["env", "stdbuf"]),
        ("sudo chmod +x script.sh", "chmod", {}, ["sudo"]),
    ]

    for cmd, expected_root, expected_envs, expected_wrappers in cases:
        s = CommandStripper(cmd)
        s.strip()
        r = s.report()
        assert r["Root Binary"] == expected_root, f"{cmd}: got {r['Root Binary']!r}"
        assert r["Env Vars"] == expected_envs, f"{cmd}: got {r['Env Vars']!r}"
        assert r["Wrappers"] == expected_wrappers, f"{cmd}: got {r['Wrappers']!r}"

