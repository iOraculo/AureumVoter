from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

if "playwright" not in sys.modules:
    pw_mod = types.ModuleType("playwright")
    pw_async = types.ModuleType("playwright.async_api")

    class PlaywrightTimeoutError(Exception):
        pass

    pw_async.Browser = object
    pw_async.BrowserContext = object
    pw_async.Page = object
    pw_async.TimeoutError = PlaywrightTimeoutError
    pw_async.async_playwright = MagicMock()
    pw_mod.async_api = pw_async
    sys.modules["playwright"] = pw_mod
    sys.modules["playwright.async_api"] = pw_async

import bot_aureum as bot
import web_ui


class TestWebUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.config_path = self.tmp_path / "config.json"
        self.status_path = self.tmp_path / "status_contas.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "url_base": "https://aureumro.com",
                    "prefixo_usuario": "hero",
                    "total_numericas": 2,
                    "senha_padrao": "segredo123",
                    "contas_extras": [{"usuario": "vip", "senha": "vip_pass"}],
                }
            ),
            encoding="utf-8",
        )
        self.app = web_ui.PainelApp(
            config_path=self.config_path, status_path=self.status_path
        )
        self.server = web_ui.criar_servidor(self.app, host="127.0.0.1", porta=0)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            return err.code, json.loads(raw) if raw.startswith("{") else {"erro": raw}

    def test_serve_static_ui_assets(self) -> None:
        for path in ("/", "/styles.css", "/app.js"):
            with urllib.request.urlopen(self.base_url + path, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(resp.read()), 100)

    def test_state_nao_expoe_senhas_e_lista_contas(self) -> None:
        code, data = self._req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertNotIn("segredo123", json.dumps(data))
        self.assertNotIn("vip_pass", json.dumps(data))
        usuarios = [c["usuario"] for c in data["contas"]]
        self.assertEqual(usuarios, ["hero", "hero1", "hero2", "vip"])
        self.assertTrue(data["config"]["tem_senha_padrao"])

    def test_crud_contas_incluindo_exclusao_de_conta_gerada_por_prefixo(self) -> None:
        # Remove uma conta que veio de prefixo_usuario ("hero1")
        code, res = self._req("DELETE", "/api/accounts/hero1")
        self.assertEqual(code, 200)
        self.assertTrue(res["removida"])

        # Adiciona nova conta individual
        code, res = self._req(
            "POST",
            "/api/accounts",
            {"modo": "unica", "usuario": "nova1", "usar_senha_padrao": True},
        )
        self.assertEqual(code, 201)
        self.assertEqual(res["adicionadas"], ["nova1"])

        # Adiciona em lote (ignora duplicada "nova1")
        code, res = self._req(
            "POST",
            "/api/accounts",
            {
                "modo": "lote",
                "prefixo": "nova",
                "inicio": 1,
                "fim": 3,
                "incluir_base": False,
                "usar_senha_padrao": True,
            },
        )
        self.assertEqual(code, 201)
        self.assertEqual(res["adicionadas"], ["nova2", "nova3"])
        self.assertEqual(res["ignoradas"], ["nova1"])

        # Pausa "hero2" e atualiza senha
        code, _ = self._req(
            "PUT",
            "/api/accounts/hero2",
            {"pausada": True, "usar_senha_padrao": False, "senha": "outra"},
        )
        self.assertEqual(code, 200)

        # Confirma que montar_contas respeita pausa e mantém demais contas intactas
        cfg = bot.carregar_config(self.config_path)
        ativas = [c.usuario for c in bot.montar_contas(cfg)]
        self.assertEqual(ativas, ["hero", "vip", "nova1", "nova2", "nova3"])
        todas = {c.usuario: c.senha for c in bot.montar_contas(cfg, incluir_pausadas=True)}
        self.assertEqual(todas["hero2"], "outra")
        self.assertEqual(todas["vip"], "vip_pass")

    def test_settings_preserva_senha_padrao_quando_nao_enviada(self) -> None:
        code, _ = self._req(
            "PUT",
            "/api/settings",
            {"paralelo": 3, "headless": True, "timezone": "America/Sao_Paulo"},
        )
        self.assertEqual(code, 200)
        cfg = bot.carregar_config(self.config_path)
        self.assertEqual(cfg["paralelo"], 3)
        self.assertTrue(cfg["headless"])
        self.assertEqual(cfg["senha_padrao"], "segredo123")

        # URL inválida retorna 400
        code_err, _ = self._req("PUT", "/api/settings", {"url_base": "invalida"})
        self.assertEqual(code_err, 400)

    def test_agendamento_12h_windows_mockado(self) -> None:
        xml_capturado: list[str] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> MagicMock:
            if "/Create" in cmd and "/XML" in cmd:
                xml_idx = cmd.index("/XML") + 1
                xml_capturado.append(Path(cmd[xml_idx]).read_bytes().decode("utf-16"))
                return MagicMock(
                    returncode=0,
                    stdout="ÊXITO: Tarefa criada.".encode("cp850"),
                    stderr=b"",
                )
            if "/XML" in cmd:
                return MagicMock(
                    returncode=0,
                    stdout=(
                        b"<StartBoundary>2026-12-02T08:30:00</StartBoundary>"
                        b"<StartBoundary>2026-12-01T20:30:00</StartBoundary>"
                    ),
                    stderr=b"",
                )
            return MagicMock(
                returncode=0,
                stdout=(
                    "Hora de Início: 08:30:00\n"
                    "Próxima Execução: 01/12/2026 20:30:00\n"
                    "Hora de Início: 20:30:00\n"
                    "Próxima Execução: 01/12/2026 20:30:00\n"
                ).encode("cp850"),
                stderr=b"",
            )

        with (
            patch.object(web_ui.platform, "system", return_value="Windows"),
            patch.object(web_ui.subprocess, "run", side_effect=fake_run) as run_mock,
        ):
            code, data = self._req("POST", "/api/schedule", {"hora_inicial": "08:30"})
            self.assertEqual(code, 200)
            self.assertTrue(data["ativo"])
            self.assertEqual(data["hora_inicial"], "08:30")
            self.assertEqual(data["horarios"], ["08:30", "20:30"])
            self.assertEqual(len(xml_capturado), 1)
            self.assertEqual(xml_capturado[0].count("<CalendarTrigger>"), 2)
            self.assertNotIn("<Repetition>", xml_capturado[0])
            self.assertIn("T08:30:00</StartBoundary>", xml_capturado[0])
            self.assertIn("T20:30:00</StartBoundary>", xml_capturado[0])
            self.assertIn("<LogonType>InteractiveToken</LogonType>", xml_capturado[0])
            args_create = run_mock.call_args_list[0][0][0]
            self.assertIn("/XML", args_create)

            # Consulta com 2 gatilhos não deve sobrescrever hora_inicial com o 2º gatilho (20:30)
            code_get, data_get = self._req("GET", "/api/schedule")
            self.assertEqual(code_get, 200)
            self.assertEqual(data_get["hora_inicial"], "08:30")
            self.assertEqual(data_get["horarios"], ["08:30", "20:30"])

            code_del, _ = self._req("DELETE", "/api/schedule")
            self.assertEqual(code_del, 200)

    def test_xml_tarefa_12h_apos_primeiro_horario_agenda_segundo_no_mesmo_dia(self) -> None:
        # Atualiza às 06:37 para 06:30 / 18:30 -> 06:30 vai para amanhã, 18:30 fica para HOJE!
        agora = datetime(2026, 12, 2, 6, 37, 43)
        xml = web_ui._gerar_xml_tarefa_12h(
            "06:30", self.config_path, self.status_path, agora=agora
        )
        self.assertIn("<StartBoundary>2026-12-03T06:30:00</StartBoundary>", xml)
        self.assertIn("<StartBoundary>2026-12-02T18:30:00</StartBoundary>", xml)
        self.assertEqual(xml.count("<CalendarTrigger>"), 2)
        self.assertNotIn("<Repetition>", xml)

    def test_screenshots_bloqueia_path_traversal(self) -> None:
        req = urllib.request.Request(self.base_url + "/api/screenshots/..%2Fbot_aureum.py")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_servidor_ignora_connection_aborted(self) -> None:
        with patch("sys.stderr") as stderr_mock:
            try:
                raise ConnectionAbortedError(10053, "aborted by host")
            except ConnectionAbortedError:
                self.server.handle_error(None, ("127.0.0.1", 12345))
            stderr_mock.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
