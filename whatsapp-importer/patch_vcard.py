# SPDX-License-Identifier: AGPL-3.0-only
"""Build-time patch for whatsapp-chat-exporter: skip vCards whose chat was not loaded (see Dockerfile)."""
import pathlib

import Whatsapp_Chat_Exporter.android_handler as h

p = pathlib.Path(h.__file__)
s = p.read_text()
old = '    message = data.get_chat(row["key_remote_jid"]).get_message(row["message_row_id"])\n'
new = ('    chat = data.get_chat(row["key_remote_jid"])\n'
       '    message = chat.get_message(row["message_row_id"]) if chat is not None else None\n'
       '    if message is None:\n'
       '        return\n')
assert s.count(old) == 1, "android_handler changed: re-check the vCard patch"
p.write_text(s.replace(old, new))
print("patched", p)
