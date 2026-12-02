#!/bin/zsh
/usr/bin/python3 "$HOME/.local/share/agentrelay/current/console.py" open
if [ $? -ne 0 ]; then
  read "?按回车关闭窗口…"
fi
