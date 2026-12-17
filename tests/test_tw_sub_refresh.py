from __future__ import annotations

import unittest

from watcher.tw_sub_refresh import differences, find_node, node_in_config, outbound_of, parse_sub

LINE = ("vless://{uuid}@{addr}:443?encryption=none&security=tls&sni=media.example.com&fp=chrome&type=ws"
        "&host=media.example.com&path=%2Fabc%2F22112#{name}")


def sub(*nodes):
    return "\n".join(LINE.format(uuid=u, addr=a, name=n) for u, a, n in nodes)


class TwSubRefreshTest(unittest.TestCase):
    def test_parse_skips_cdn_copies_and_finds_the_whole_tag(self):
        raw = sub(("u1", "156.224.29.157", "%E4%B8%AD%E5%9C%8B%E5%8F%B0%E7%81%A3-TW-4789%C2%B7%E6%A1%83%E5%9C%92"),
                  ("u1", "104.25.20.20", "%E4%B8%AD%E5%9C%8B%E5%8F%B0%E7%81%A3-TW-4789%C2%B7%E6%A1%83%E5%9C%92%C2%B7CDN"),
                  ("u2", "156.224.29.157", "TW-47890"))
        nodes = parse_sub(raw)
        self.assertEqual(len(nodes), 2)
        node = find_node(nodes, "TW-4789")
        self.assertEqual((node["address"], node["uuid"], node["path"]), ("156.224.29.157", "u1", "/abc/22112"))
        self.assertEqual(find_node(nodes, "TW-47890")["uuid"], "u2")
        self.assertIsNone(find_node(nodes, "TW-1"))

    def test_a_new_entry_address_is_a_difference(self):
        node = parse_sub(sub(("u1", "156.224.29.157", "TW-4789")))[0]
        config = {"outbounds": [outbound_of(dict(node, address="45.78.30.28"), "tw4789"), {"tag": "direct"}]}
        old = node_in_config(config, "tw4789")
        self.assertEqual(differences(old, node), ["address 45.78.30.28 → 156.224.29.157"])
        self.assertEqual(differences(node_in_config({"outbounds": [outbound_of(node, "tw4789")]}, "tw4789"), node), [])
        # A new UUID is named, never shown.
        self.assertEqual(differences(old, dict(node, address="45.78.30.28", uuid="secret")), ["UUID"])


if __name__ == "__main__":
    unittest.main()
