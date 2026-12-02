#!/bin/zsh
cd "$(dirname "$0")" || exit 1
/usr/bin/python3 - <<'PY'
from relay import Relay
r = Relay()
c = r.config()
c['enabled'] = False
r.save_config(c)
print('AgentRelay 已暂停，不会再开始发送新的继续指令。')
PY
