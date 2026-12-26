"""Process ownership. Only dashboard hosts can launch the Feishu loopback client."""
ROLES = ("all", "control-plane", "worker", "api", "coordinator", "consumer")
DASHBOARD = frozenset(("all", "control-plane"))
COORDINATION = DASHBOARD | {"coordinator"}
EXECUTION = frozenset(("all", "worker"))
