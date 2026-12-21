#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker Go-template subset
"""

from unittest import TestCase, main

from udocker.utils.gotemplate import render, render_table


class GoTemplateTestCase(TestCase):
    """Rendering of the {{...}} placeholders docker --format accepts"""

    def setUp(self):
        self.data = {
            "ID": "abc123",
            "Names": "web",
            "N": 3,
            "Zero": 0,
            "Empty": [],
            "Path": "/opt/app",
            "State": {"Status": "running", "ExitCode": 0},
            "List": ["a", "b"],
            "Mounts": [{"Source": "/s1", "Destination": "/d1"},
                       {"Source": "/s2", "Destination": "/d2"}],
            "Env": ["A=1", "B=2"],
            "Labels": {"z": "1", "a": "2"},
        }

    def test_01_fields(self):
        """Test01 scalars, nested paths and literal text"""
        self.assertEqual(render("{{.Names}}", self.data), "web")
        self.assertEqual(render("{{.State.Status}}", self.data), "running")
        self.assertEqual(render("id={{.ID}} n={{.N}}", self.data),
                         "id=abc123 n=3")
        self.assertEqual(render("plain", self.data), "plain")

    def test_01a_go_field_names(self):
        """Test01a Go struct field names resolve against lower camel keys"""
        data = {"Client": {"ApiVersion": "1.44", "GoVersion": "python 3.15"},
                "Server": {"MinAPIVersion": "1.24"}}
        self.assertEqual(render("{{.Client.APIVersion}}", data), "1.44")
        self.assertEqual(render("{{.Client.ApiVersion}}", data), "1.44")
        self.assertEqual(render("{{.Client.goversion}}", data),
                         "python 3.15")
        self.assertEqual(render("{{.Server.Missing}}", data), "<no value>")

    def test_02_json_and_missing(self):
        """Test02 json function, missing paths and escapes"""
        self.assertEqual(render("{{json .State}}", self.data),
                         '{"ExitCode":0,"Status":"running"}')
        self.assertEqual(render("{{.Missing}}", self.data), "<no value>")
        self.assertEqual(render("{{.State.Missing}}", self.data),
                         "<no value>")
        self.assertEqual(render("a\\tb\\nc", self.data), "a\tb\nc")

    def test_03_edge_cases(self):
        """Test03 lists, quotes, unclosed placeholders and empty input"""
        self.assertEqual(render("{{.List}}", self.data), '["a","b"]')
        self.assertEqual(render('{{"text"}}', self.data), "text")
        self.assertEqual(render("{{.ID", self.data), "{{.ID")
        self.assertEqual(render("", self.data), "")
        self.assertEqual(render(None, self.data), "")

    def test_04_conditionals(self):
        """Test04 if/else/end truthiness, nesting and else-if chains"""
        self.assertEqual(render("{{if .State}}up{{else}}down{{end}}",
                                self.data), "up")
        self.assertEqual(render("{{if .Missing}}up{{else}}down{{end}}",
                                self.data), "down")
        self.assertEqual(render("{{if .Empty}}up{{else}}down{{end}}",
                                self.data), "down")
        self.assertEqual(render("{{if .Zero}}up{{else}}down{{end}}",
                                self.data), "down")
        self.assertEqual(render("{{if .Missing}}a{{else if .State}}b"
                                "{{else}}c{{end}}", self.data), "b")
        self.assertEqual(render("{{if .State}}"
                                "{{if .State.Missing}}x{{end}}y{{end}}",
                                self.data), "y")

    def test_05_range(self):
        """Test05 range over lists, maps and the else branch"""
        self.assertEqual(render("{{range .List}}[{{.}}]{{end}}", self.data),
                         "[a][b]")
        self.assertEqual(render("{{range .Mounts}}"
                                "{{.Source}}:{{.Destination}} {{end}}",
                                self.data), "/s1:/d1 /s2:/d2 ")
        self.assertEqual(render("{{range .Labels}}{{.}}{{end}}", self.data),
                         "21")
        self.assertEqual(render("{{range .Empty}}x{{else}}none{{end}}",
                                self.data), "none")
        self.assertEqual(render("{{range .N}}x{{else}}none{{end}}",
                                self.data), "none")

    def test_06_print_and_with(self):
        """Test06 println inside range and with changing the dot"""
        self.assertEqual(render("{{range .Env}}{{println .}}{{end}}",
                                self.data), "A=1\nB=2\n")
        self.assertEqual(render("{{print .Names}}!", self.data), "web!")
        self.assertEqual(render("{{with .State}}{{.Status}}{{end}}",
                                self.data), "running")
        self.assertEqual(render("{{with .Missing}}x{{else}}none{{end}}",
                                self.data), "none")

    def test_07_unclosed_blocks(self):
        """Test07 unclosed or stray block actions render best effort"""
        self.assertEqual(render("{{if .Names}}yes", self.data), "yes")
        self.assertEqual(render("a{{end}}b", self.data), "ab")
        self.assertEqual(render("{{if}}x{{end}}", self.data), "")

    def test_08_trim_markers(self):
        """Test08 {{- and -}} strip the whitespace around an action"""
        self.assertEqual(render("a {{- .Names -}} b", self.data), "awebb")
        self.assertEqual(render("{{range .Env}}{{.}}, {{end -}}\n",
                                self.data), "A=1, B=2, ")
        self.assertEqual(render("a {{- .Missing -}} b", self.data),
                         "a<no value>b")

    def test_09_functions(self):
        """Test09 docker formatting functions"""
        self.assertEqual(render("{{upper .Names}}", self.data), "WEB")
        self.assertEqual(render("{{lower .Names}}", self.data), "web")
        self.assertEqual(render("{{title .Names}}", self.data), "Web")
        self.assertEqual(render('{{split .Names "e"}}', self.data),
                         '["w","b"]')
        self.assertEqual(render('{{join .List ", "}}', self.data), "a, b")
        self.assertEqual(render("{{pad .Names 1 2}}", self.data), " web  ")
        self.assertEqual(render("{{truncate .Names 2}}", self.data), "we")
        self.assertEqual(render("{{len .List}}", self.data), "2")
        self.assertEqual(render('{{index .State "Status"}}', self.data),
                         "running")
        self.assertEqual(render("{{index .List 1}}", self.data), "b")
        self.assertEqual(render("{{json (.State)}}", self.data),
                         '{"ExitCode":0,"Status":"running"}')

    def test_10_pipelines(self):
        """Test10 pipelines and parenthesized arguments"""
        self.assertEqual(render("{{.Names | upper}}", self.data), "WEB")
        self.assertEqual(render("{{.Names | lower}}", self.data), "web")
        self.assertEqual(render('{{join (split .Path "/") "-"}}',
                                self.data), "-opt-app")
        self.assertEqual(render('{{index (split .Path "/") 2}}',
                                self.data), "app")

    def test_11_comparisons(self):
        """Test11 comparison and boolean functions in blocks"""
        self.assertEqual(render('{{if eq .Names "web"}}yes{{else}}no{{end}}',
                                self.data), "yes")
        self.assertEqual(render('{{if ne .Names "web"}}yes{{else}}no{{end}}',
                                self.data), "no")
        self.assertEqual(render("{{if gt .N 2}}big{{else}}small{{end}}",
                                self.data), "big")
        self.assertEqual(render("{{if not .Empty}}empty{{end}}",
                                self.data), "empty")
        self.assertEqual(render("{{if and .Names .State}}both{{end}}",
                                self.data), "both")
        self.assertEqual(render("{{if or .Empty .Names}}one{{end}}",
                                self.data), "one")
        self.assertEqual(render('{{if .Names | eq "web"}}pipe{{end}}',
                                self.data), "pipe")
        self.assertEqual(render("{{nosuch .Names}}", self.data),
                         "<no value>")
        self.assertEqual(render("{{lower .Missing}}", self.data),
                         "<no value>")

    def test_12_variables(self):
        """Test12 template variables, range declarations and the root"""
        self.assertEqual(render("{{$x := .Names}}{{$x}}!", self.data), "web!")
        self.assertEqual(render('{{$x := "a"}}{{$x = .ID}}{{$x}}',
                                self.data), "abc123")
        self.assertEqual(render("{{range $i := .List}}[{{$i}}]{{end}}",
                                self.data), "[0][1]")
        self.assertEqual(render("{{range $i, $v := .List}}{{$i}}:{{$v}} "
                                "{{end}}", self.data), "0:a 1:b ")
        self.assertEqual(render("{{range $k, $v := .Labels}}{{$k}}={{$v}} "
                                "{{end}}", self.data), "a=2 z=1 ")
        self.assertEqual(render("{{with .State}}{{$s := .Status}}{{$s}}"
                                "{{end}}", self.data), "running")
        self.assertEqual(render("{{if $ok := .N}}{{$ok}}{{end}}",
                                self.data), "3")
        self.assertEqual(render("{{range .Mounts}}{{$.Names}}:{{.Source}} "
                                "{{end}}", self.data), "web:/s1 web:/s2 ")
        self.assertEqual(render("{{$missing}}", self.data), "<no value>")

    def test_13_printf(self):
        """Test13 printf verbs, width, precision and descapes"""
        self.assertEqual(render('{{printf "%s:%d" .Names .N}}', self.data),
                         "web:3")
        self.assertEqual(render('{{printf "%v" .N}}', self.data), "3")
        self.assertEqual(render('{{printf "%-6s|" .Names}}', self.data),
                         "web   |")
        self.assertEqual(render('{{printf "%03d" .N}}', self.data), "003")
        self.assertEqual(render('{{printf "%.2f" .N}}', self.data), "3.00")
        self.assertEqual(render('{{printf "%t %q" .N .Names}}', self.data),
                         'true "web"')
        self.assertEqual(render('{{printf "%b %x" .N .N}}', self.data),
                         "11 3")
        self.assertEqual(render('{{printf "100%%"}}', self.data), "100%")
        self.assertEqual(render('{{printf "%s-%s" .Names .ID | upper}}',
                                self.data), "WEB-ABC123")


class GoTemplateTableTestCase(TestCase):
    """Table rendering of the docker --format table templates"""

    def test_01_table(self):
        """Test01 headers, rows, empty list and camel case labels"""
        records = [{"ID": "abc", "Names": "web"},
                   {"ID": "def", "Names": "db"}]
        out = render_table("table {{.ID}}\t{{.Names}}", records)
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["ID", "NAMES"])
        self.assertEqual(lines[1].split(), ["abc", "web"])
        self.assertEqual(lines[2].split(), ["def", "db"])
        self.assertEqual(render_table("table {{.Names}}", []).split(),
                         ["NAMES"])
        camel = render_table("table {{.CreatedAt}}", [{"CreatedAt": "now"}])
        self.assertEqual(camel.splitlines()[0].split(), ["CREATED", "AT"])

    def test_02_conditional_columns(self):
        """Test02 table rows follow conditions, header keeps the field name"""
        records = [{"ID": "abc", "Running": True},
                   {"ID": "def", "Running": False}]
        out = render_table("table {{.ID}}\t"
                           "{{if .Running}}UP{{else}}DOWN{{end}}", records)
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["ID", "RUNNING"])
        self.assertEqual(lines[1].split(), ["abc", "UP"])
        self.assertEqual(lines[2].split(), ["def", "DOWN"])


if __name__ == "__main__":
    main()
