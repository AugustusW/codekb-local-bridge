"""Shared by the fake model (on the host) and run_contract.py (in CodeKB's image)."""

TOOLS = "SCENARIO:tools"
TOO_LONG = "SCENARIO:too-long"
SECRET = "123456789" + ":AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"  # synthetic  # pragma: allowlist secret
# input, output, cache read, cache write of the three answers in the tools scenario
TOOLS_USAGE = [(100, 20, 0, 900), (30, 10, 900, 40), (15, 5, 940, 0)]
