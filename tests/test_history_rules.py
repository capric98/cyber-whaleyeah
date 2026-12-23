"""Check the rules of the search, with the SQL functions and the queries written in Python."""

import unittest

from search_reference import SETS, find, find_nearest, load_set, words
from whaleyeah.features.history.rules import first_search, second_search


class RuleTests(unittest.TestCase):
    def check(self, search, examples):
        for query, message, expected in examples:
            with self.subTest(query=query, message=message):
                self.assertIs(bool(search(query, {1: message})), expected)

    def test_words_are_found_in_any_spelling(self):
        self.check(find, [
            ("gpt4", "GPT-4 又降智", True), ("gpt4", "gpt 4o", True), ("gpt4", "gpt 40", False),
            ("gpt 4", "4 个人都在用 GPT", True),
            ("wifi", "Wi-Fi 7", True), ("wi-fi", "wifi 断了", True), ("b站", "B 站", True), ("k8s", "K8S 集群", True),
            ("ｉＰｈｏｎｅ", "iphone 又涨", True), ("iphone15pro", "iPhone 15 Pro 发热", True), ("2021年", "2021 年的事", True),
            ("foo_bar", "函数 foo_bar 挂了", True), ("strasse", "Hauptstraße", True), ("привет", "ПРИВЕТ", True),
        ])

    def test_parts_may_stand_in_any_order(self):
        self.check(find, [
            ("docker一直重启", "docker 更新完就一直重启", True), ("docker一直重启", "一直重启的是 docker", True),
            ("docker 重启", "重启路由器", False), ("吃kfc", "今天又去吃了 KFC", True), ("b站视频", "B站的视频糊了", True),
            ("a卡", "A 卡驱动又崩", True), ("a卡", "拿a股的钱办了张卡", False), ("v我50", "KFC 疯狂星期四，v我 50", True),
        ])

    def test_short_words_and_numbers_are_found_only_as_a_whole(self):
        self.check(find, [
            ("postgres", "PostgreSQL 19", True), ("gre", "agreement", True), ("pg", "PG 19", True), ("pg", "jpg 图片", False),
            ("pg", "pgsql", False), ("16g", "加了条 16GB 内存", True), ("16g", "116g", False), ("4070t", "4070 Ti", True),
            ("15", "2015年", False), ("15", "iphone15", True), ("9.9", "瑞幸 9.9 一杯", True), ("9.9", "19.9 一杯", False),
            ("9.9", "9.95", False), ("3.14", "python3.14 真香", True), ("plan b", "plan b", True), ("plan b", "plan a", False),
            ("plan b", "b 计划", False), ("plan b", "plan bc", False), ("пг", "спг", False),
        ])

    def test_chinese_is_found_as_typed_or_by_neighbours(self):
        self.check(find, [
            ("小明", "王小明今天请假了", True), ("猫", "买了猫粮", True), ("王小明", "王明小", False),
            ("数据库迁移", "昨天迁移了数据库", True), ("数据库迁移", "数据迁移", False), ("数据库迁移", "数据库在迁", False),
            ("数据库迁移", "数据 迁移 据库", True), ("数据库迁移", "数据 迁移 库迁", True), ("数据库迁移", "据库迁移", False),
        ])

    def test_signs_count_inside_a_name_and_alone(self):
        self.check(find, [
            ("node.js", "Node.js 升级", True), ("node.js", "装了 node_js", False), ("node.js", "nodeejs", False),
            ("c++", "C++ 真难", True), ("c++", "c 盘满了", False), ("C#", "写 c# 的", True), ("c#", "c 盘满了", False),
            ("重启？", "又重启了", True), ("😂", "哈哈😂😂", True), ("猫😂", "买了猫粮", True), ("猫 😂", "买了猫粮", False),
            ("？", "什么？", False), ("(1+1)", "1+1 等于几", True), ("👩‍💻", "👩‍💻", True),
        ])

    def test_query_without_a_key_finds_nothing(self):
        for query in ("", " ", "b", "7", "?", "a b"):
            self.assertIsNone(first_search(words(query)), query)
            self.assertEqual(second_search(words(query)), [], query)

    def test_a_word_may_have_one_mistake(self):
        self.check(find_nearest, [
            # wrong, missing, too many, swapped
            ("clouxfoare", "Cloudflare 崩了", False), ("clouxflare", "Cloudflare 崩了", True), ("cloudfare", "Cloudflare 崩了", True),
            ("cloudfllare", "Cloudflare 崩了", True), ("cluodflare", "Cloudflare 崩了", True), ("postgers", "PostgreSQL 19 出了", True),
            ("chormebook", "买了个 Chromebook", True), ("cluade", "Claude 又挂了", True),
            # four letters allow only a missing one and two that are swapped
            ("hhbk", "我的 HHKB", True), ("stem", "Steam 打折", True), ("logo", "log 在哪", False), ("lago", "logo", False),
            ("gti", "git push", False),
            # only at the start of a word, and with the right first character
            ("logo", "看 reflog", False), ("ostgers", "PostgreSQL", False), ("postgers", "xpostgres", False),
            ("kostgres", "postgres", False),
            # digits and signs have to be right
            ("iphnoe15", "iPhone 15 发热", True), ("iphnoe15", "iPhone 14 发热", False), ("iphnoe15", "iphone 155", False),
            ("iphone15", "iphone 5", False),
            ("4090", "4080 降价", False), ("15iphnoe", "15 iPhone", True), ("15iphnoe", "115 iPhone", False),
            ("ndoes.js", "nodes.js", True), ("ndoes.js", "nodes_js", False), ("nodes.js", "nodesjs", False),
            ("nodes.js", "nodesj.s", False), ("iphone15", "iphone 1x5", False),
            # also with a letter missing right before them
            ("iphon15", "iPhone 15 发热", True), ("iphon15", "iPhone 14 发热", False), ("iphon15", "iphone 155", False),
            ("window11", "Windows 11", True), ("window11", "windows 7", False), ("nod.js", "Node.js", True),
            ("nod.js", "nodejs", False), ("notepa++", "Notepad++", True), ("gtx1080", "gtxx 1080", False), ("ab12cd", "abc12cd", True),
            ("internationalisation", "internationalization", True), ("internationalisations", "internationalizations", False),
        ])

    def test_chinese_may_have_one_mistake(self):
        self.check(find_nearest, [
            ("王晓明", "王小明请假", True), ("王晓明", "王明请假", True), ("王小名", "王小明请假", True), ("汪小明", "王小明请假", True),
            ("王晓明", "王大小明", False), ("王晓明", "王\n明", False), ("换电池", "换完电池了", True), ("睡觉", "睡个大觉", True),
            ("睡觉", "睡一个大觉", False), ("睡觉", "睡\n觉", False), ("登陆", "登录不上", False), ("a卡", "a股和卡", False),
            ("横向对比", "横向比较一下", True), ("数据苦迁移", "数据库迁移完了", True), ("一二三四五六七八九十甲", "一二三四五六七八九十", False),
        ])

    def test_most_conditions_win_and_then_the_fewest_mistakes(self):
        self.assertEqual(find_nearest("react 教程", {1: "react 真难", 2: "reach out", 3: "看教程学 rust"}), [3, 1])
        self.assertEqual(find_nearest("docker 日志 清理", {1: "docker 日志在哪", 2: "docker", 3: "清理"}), [1])
        self.assertEqual(find_nearest("dokcer iphnoe 日志", {1: "docker iphone 日志", 2: "dokcer iphnoe"}), [1])
        self.assertEqual(find_nearest("数据库迁移", {1: "迁移", 2: "数据和迁移", 3: "数据"}), [2])
        self.check(find_nearest, [
            ("dokcer 重启", "docker 又挂了", True), ("docker 崇启", "docker 又挂了", True), ("plan b", "plan a", True),
            ("刷windows", "刷 win", False), ("刷windows", "windows 真慢", True),
        ])

    def test_too_many_conditions_get_no_second_search(self):
        some = "docker 日志 清理 重启 迁移 备份 恢复 升级"
        self.assertEqual(len(second_search(words(f"{some} b"))), 8)  # a single character does not count
        self.assertEqual(second_search(words(f"{some} 降级")), [])

    def test_repeated_parts_count_once(self):
        for query, repeated in (
            ("docker 日志", "docker 日志 docker 日志 Docker"), ("？ 猫", "？ ？ 猫 猫"), ("数据库迁移", "数据库迁移 数据库迁移"),
        ):
            self.assertEqual(first_search(words(repeated)), first_search(words(query)))
            self.assertEqual(second_search(words(repeated)), second_search(words(query)))
        # One character that stands for a sentence, as often as a query can hold it
        self.assertLess(len(first_search(words("ﷺ" * 250)).patterns), 20)
        self.assertEqual(find_nearest("docker docker 日志", {1: "日志", 2: "docker"}), [2, 1])

    def test_each_list_of_keys_is_needed(self):
        [condition] = second_search(["postgers"])
        lists = [set(keys) for keys in condition.keys]
        self.assertEqual(len(lists), 11)
        self.assertIn({"po", "os", "st", "tg", "gr", "re", "es"}, lists)
        self.assertGreaterEqual(min(map(len, lists)), 5)
        self.assertFalse(any(a < b for a in lists for b in lists))

    def test_sets_of_queries_find_what_they_found_when_the_rules_were_made(self):
        self.assertEqual(len(SETS), 5)
        for path in SETS:
            texts, queries = load_set(path)
            for query in queries:
                with self.subTest(file=path.name, query=query["query"]):
                    self.assertEqual(find(query["query"], texts), query["found"])
                    self.assertEqual(find_nearest(query["query"], texts), query["nearest"])


if __name__ == "__main__":
    unittest.main()
