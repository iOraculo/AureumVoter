from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

# Permite rodar a suíte de testes mesmo sem o Playwright instalado no ambiente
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


def _make_args(**overrides: object) -> argparse.Namespace:
    defaults = {
        "headless": False,
        "visivel": False,
        "so_roleta": False,
        "so_votos": False,
        "conta": None,
        "forcar": False,
        "paralelo": None,
        "tentativas": None,
        "navegador": None,
        "status": False,
        "config": None,
        "status_file": None,
        "loop": False,
        "intervalo_min": None,
        "sem_pausa": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class TestConfigAndAccounts(unittest.TestCase):
    def test_montar_contas_deduplica_e_aplica_senhas(self) -> None:
        cfg = {
            **bot.DEFAULT_CONFIG,
            "prefixo_usuario": "acc",
            "total_numericas": 2,
            "senha_padrao": "padrao123",
            "contas_extras": [
                "acc1",  # duplicada
                "extra_str",
                {"usuario": "extra_dict", "senha": "custom456"},
                {"usuario": "extra_sem_senha"},
            ],
        }
        contas = bot.montar_contas(cfg)
        self.assertEqual(
            [(c.usuario, c.senha) for c in contas],
            [
                ("acc", "padrao123"),
                ("acc1", "padrao123"),
                ("acc2", "padrao123"),
                ("extra_str", "padrao123"),
                ("extra_dict", "custom456"),
                ("extra_sem_senha", "padrao123"),
            ],
        )

    def test_carregar_config_respeita_variaveis_ambiente(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps({"prefixo_usuario": "u", "senha_padrao": "old"}),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "AUREUM_SENHA": "env_secret",
                    "AUREUM_WEBHOOK_DISCORD": "https://discord.example/hook",
                },
            ):
                cfg = bot.carregar_config(cfg_path)
        self.assertEqual(cfg["senha_padrao"], "env_secret")
        self.assertEqual(cfg["webhook_discord"], "https://discord.example/hook")

    def test_validar_config_detecta_erros(self) -> None:
        contas = [bot.ContaConfig(usuario="u1", senha="")]
        with self.assertRaises(ValueError):
            bot.validar_config(bot.DEFAULT_CONFIG, contas, validar_credenciais=True)

        # Em modo --status (validar_credenciais=False), senha vazia não deve falhar
        bot.validar_config(bot.DEFAULT_CONFIG, contas, validar_credenciais=False)

        cfg_url_ruim = {**bot.DEFAULT_CONFIG, "url_base": "aureumro.com"}
        with self.assertRaises(ValueError):
            bot.validar_config(cfg_url_ruim, contas, validar_credenciais=False)


class TestStatusAndCooldowns(unittest.TestCase):
    def test_carregar_e_salvar_status_atomico(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            self.assertEqual(bot.carregar_status(td_path / "inexistente.json"), {})

            corrompido = td_path / "corrompido.json"
            corrompido.write_text("{json invalido", encoding="utf-8")
            self.assertEqual(bot.carregar_status(corrompido), {})

            valido = td_path / "status.json"
            dados = {"u1": {"roleta": True, "votos_cooldown": 2}}
            bot.salvar_status_atomico(valido, dados)
            self.assertEqual(bot.carregar_status(valido), dados)

    def test_timezone_compativel_com_timestamps_naive_e_aware(self) -> None:
        tz = ZoneInfo("America/Sao_Paulo")
        agora_aware = datetime(2026, 12, 1, 15, 0, 0, tzinfo=tz)
        reg_naive = {
            "roleta": True,
            "roleta_em": "2026-12-01T10:00:00",
            "votos_cooldown": 2,
            "votos_em": "2026-12-01T12:00:00",
        }
        self.assertTrue(bot.roleta_concluida_hoje(reg_naive, agora_aware))
        self.assertTrue(bot.votos_em_cooldown(reg_naive, agora_aware, 11, 2))
        restante = bot.tempo_restante_votos(reg_naive, agora_aware, 11, 2)
        self.assertEqual(restante, timedelta(hours=8))

        # Timestamp aware com agora naive (mesmo instante no fuso local)
        agora_naive = agora_aware.astimezone().replace(tzinfo=None)
        reg_aware = {
            "roleta": True,
            "roleta_em": agora_aware.isoformat(),
            "votos_cooldown": 2,
            "votos_em": (agora_aware - timedelta(hours=12)).isoformat(),
        }
        self.assertFalse(bot.votos_em_cooldown(reg_aware, agora_naive, 11, 2))

    def test_calcular_proximo_ciclo_segundos(self) -> None:
        agora = datetime(2026, 12, 1, 10, 0, 0)
        contas = [bot.ContaConfig("u1", "pw")]
        status = {
            "u1": {
                "roleta": True,
                "roleta_em": "2026-12-01T09:00:00",
                "votos_cooldown": 2,
                "votos_em": "2026-12-01T08:00:00",
            }
        }
        # Faltam 9h para o cooldown de 11h (+60s de margem) -> 9*3600 + 60 = 32460s
        espera = bot.calcular_proximo_ciclo_segundos(
            contas, status, bot.DEFAULT_CONFIG, _make_args(), agora
        )
        self.assertEqual(espera, 9 * 3600 + 60)

        # Intervalo fixo tem precedência
        espera_fixa = bot.calcular_proximo_ciclo_segundos(
            contas, status, bot.DEFAULT_CONFIG, _make_args(intervalo_min=30), agora
        )
        self.assertEqual(espera_fixa, 1800)

        # Conta pendente sem status -> backoff de 15 min
        espera_backoff = bot.calcular_proximo_ciclo_segundos(
            contas, {}, bot.DEFAULT_CONFIG, _make_args(), agora
        )
        self.assertEqual(espera_backoff, 15 * 60)

    def test_limpar_arquivos_antigos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            antigo = td_path / "bot_2020-01-01.log"
            recente = td_path / "bot_recente.log"
            antigo.write_text("old", encoding="utf-8")
            recente.write_text("new", encoding="utf-8")

            ts_antigo = time.time() - (30 * 86400)
            os.utime(antigo, (ts_antigo, ts_antigo))

            removidos = bot.limpar_arquivos_antigos(td_path, "bot_*.log", 14)
            self.assertEqual(removidos, 1)
            self.assertFalse(antigo.exists())
            self.assertTrue(recente.exists())


class TestAsyncFlows(unittest.IsolatedAsyncioTestCase):
    def _mock_browser(self, close_raises: bool = False) -> tuple[MagicMock, MagicMock, MagicMock]:
        page = MagicMock()
        page.is_closed.return_value = False
        page.set_default_timeout = MagicMock()
        page.screenshot = AsyncMock()

        context = MagicMock()
        context.pages = [page]
        context.new_page = AsyncMock(return_value=page)
        context.route = AsyncMock()
        if close_raises:
            context.close = AsyncMock(side_effect=RuntimeError("browser crashed"))
        else:
            context.close = AsyncMock()

        browser = MagicMock()
        browser.new_context = AsyncMock(return_value=context)
        return browser, context, page

    async def test_so_votos_falha_retorna_erro_e_nao_parcial(self) -> None:
        browser, _, _ = self._mock_browser()
        conta = bot.ContaConfig("u1", "pw")
        logger = MagicMock()

        with tempfile.TemporaryDirectory() as td:
            status_path = Path(td) / "status.json"
            with (
                patch.object(bot, "fazer_login", new=AsyncMock()),
                patch.object(bot, "executar_votacao", new=AsyncMock(return_value=(False, 1))),
                patch.object(bot, "salvar_screenshot_erro", new=AsyncMock()),
            ):
                res = await bot.processar_conta(
                    browser=browser,
                    conta=conta,
                    status={},
                    status_path=status_path,
                    status_lock=asyncio.Lock(),
                    config=bot.DEFAULT_CONFIG,
                    args=_make_args(so_votos=True),
                    logger=logger,
                    tentativa_num=1,
                    headless=True,
                )

        self.assertEqual(res.status, "ERRO")
        self.assertTrue(res.roleta_ignorada)
        self.assertFalse(res.votos_ok)
        browser.new_context.return_value.route.assert_awaited_once()

    async def test_roleta_ok_votos_falha_retorna_parcial_e_finally_seguro(self) -> None:
        browser, _, _ = self._mock_browser(close_raises=True)
        conta = bot.ContaConfig("u1", "pw")
        logger = MagicMock()
        status: dict[str, object] = {}

        with tempfile.TemporaryDirectory() as td:
            status_path = Path(td) / "status.json"
            with (
                patch.object(bot, "fazer_login", new=AsyncMock()),
                patch.object(bot, "executar_roleta", new=AsyncMock(return_value=True)),
                patch.object(bot, "executar_votacao", new=AsyncMock(side_effect=RuntimeError("timeout"))),
                patch.object(bot, "salvar_screenshot_erro", new=AsyncMock()),
            ):
                res = await bot.processar_conta(
                    browser=browser,
                    conta=conta,
                    status=status,
                    status_path=status_path,
                    status_lock=asyncio.Lock(),
                    config=bot.DEFAULT_CONFIG,
                    args=_make_args(),
                    logger=logger,
                    tentativa_num=1,
                )

        self.assertEqual(res.status, "PARCIAL")
        self.assertTrue(res.roleta_ok)
        self.assertFalse(res.votos_ok)
        self.assertIn("u1", status)

    async def test_executar_votacao_aguarda_cooldown_e_insuficiente(self) -> None:
        popup_tab = MagicMock()
        popup_tab.is_closed.return_value = False
        popup_tab.close = AsyncMock()

        context = MagicMock()
        page = MagicMock()
        context.pages = [page, popup_tab]
        page.is_closed.return_value = False
        page.wait_for_load_state = AsyncMock()
        page.wait_for_function = AsyncMock()
        page.mouse.wheel = AsyncMock()
        page.bring_to_front = AsyncMock()

        # Simula a transição real vista no site:
        # 1) 1º voto contabilizado, 2º ainda aguardando votação
        # 2) 1º já em cooldown, 2º voto contabilizado
        # 3) ambos finalmente em AGUARDANDO COOLDOWN
        telas = [
            "✓ VOTO CONTABILIZADO\nAGUARDANDO VOTAÇÃO...",
            "AGUARDANDO COOLDOWN\n✓ VOTO CONTABILIZADO",
            "AGUARDANDO COOLDOWN\nAGUARDANDO COOLDOWN",
        ]

        async def fake_inner_text(_sel: str) -> str:
            return telas.pop(0) if telas else "AGUARDANDO COOLDOWN\nAGUARDANDO COOLDOWN"

        page.inner_text = fake_inner_text

        link_loc = MagicMock()
        link_loc.first.click = AsyncMock()

        counts = [2, 1, 0]
        botoes_loc = MagicMock()

        async def fake_count() -> int:
            return counts.pop(0) if counts else 0

        botoes_loc.count = fake_count
        botoes_loc.first.scroll_into_view_if_needed = AsyncMock()
        botoes_loc.first.click = AsyncMock()

        btn_parent = MagicMock()
        btn_parent.filter.return_value = botoes_loc
        page.locator.side_effect = lambda sel: link_loc if "Votar" in sel else btn_parent

        fast_cfg = {
            **bot.DEFAULT_CONFIG,
            "espera_confirmacao_voto_s": 0,
            "timeout_confirmacao_voto_s": 10,
        }
        with patch.object(bot.asyncio, "sleep", new=AsyncMock()):
            ok, cd = await bot.executar_votacao(context, page, "u1", fast_cfg, MagicMock())
        self.assertTrue(ok)
        self.assertEqual(cd, 2)
        self.assertEqual(botoes_loc.first.click.await_count, 2)
        # Aba do topsite só é fechada uma vez, após confirmar os cooldowns
        popup_tab.close.assert_awaited_once()

        # Agora simula timeout com apenas 1 cooldown confirmado
        page.inner_text = AsyncMock(return_value="AGUARDANDO COOLDOWN\nAGUARDANDO VOTAÇÃO...")
        tempos = iter([0.0, 0.0, 100.0])
        with (
            patch.object(bot.asyncio, "sleep", new=AsyncMock()),
            patch.object(bot.time, "monotonic", side_effect=lambda: next(tempos, 100.0)),
        ):
            ok2, cd2 = await bot.executar_votacao(context, page, "u1", fast_cfg, MagicMock())
        self.assertFalse(ok2)
        self.assertEqual(cd2, 1)

    async def test_fazer_login_trata_rate_limit_muitas_tentativas(self) -> None:
        page = MagicMock()
        page.goto = AsyncMock()
        page.wait_for_load_state = AsyncMock()

        alvo_inicial = MagicMock()
        alvo_inicial.first.wait_for = AsyncMock()

        # 1ª tentativa: campo_senha visível -> site mostra "Muitas tentativas. Aguarda 1 minuto."
        # 2ª tentativa (após aguardar 65s): campo_senha some -> login confirmado!
        senha_visivel_seq = [True, True, True, False]
        campo_senha = MagicMock()
        campo_senha.first.is_visible = AsyncMock(
            side_effect=lambda: senha_visivel_seq.pop(0) if senha_visivel_seq else False
        )
        campo_senha.first.fill = AsyncMock()

        campo_usuario = MagicMock()
        campo_usuario.first.wait_for = AsyncMock()
        campo_usuario.first.fill = AsyncMock()

        botao_entrar = MagicMock()
        botao_entrar.last.click = AsyncMock()

        def locator_side_effect(sel: str) -> MagicMock:
            if "a:has-text('Entrar')" in sel:
                return alvo_inicial
            if sel == "input[type='password']":
                return campo_senha
            if "input[type='text']" in sel:
                return campo_usuario
            return botao_entrar

        page.locator.side_effect = locator_side_effect
        page.inner_text = AsyncMock(return_value="Entrar\nMuitas tentativas. Aguarda 1 minuto.")

        rate_limiter = bot.ControleRateLimit()
        sleep_mock = AsyncMock()
        cfg = {**bot.DEFAULT_CONFIG, "espera_rate_limit_s": 65}

        with (
            patch.object(bot.asyncio, "sleep", new=sleep_mock),
            patch.object(rate_limiter, "registrar_bloqueio", new=AsyncMock()) as reg_mock,
            patch.object(rate_limiter, "aguardar_se_necessario", new=AsyncMock()),
        ):
            await bot.fazer_login(
                page,
                bot.ContaConfig("u1", "pw"),
                cfg,
                MagicMock(),
                rate_limiter=rate_limiter,
            )

        self.assertEqual(botao_entrar.last.click.await_count, 2)
        reg_mock.assert_awaited_once_with(65.0)
        self.assertTrue(any(call.args == (65.0,) for call in sleep_mock.await_args_list))

    async def test_controle_rate_limit_janela_3_logins_por_minuto(self) -> None:
        limiter = bot.ControleRateLimit(max_logins_por_janela=3, janela_s=65.0)
        logger = MagicMock()
        relogio = [0.0]

        async def fake_sleep(seg: float) -> None:
            relogio[0] += seg

        with (
            patch.object(bot.time, "monotonic", side_effect=lambda: relogio[0]),
            patch.object(bot.asyncio, "sleep", side_effect=fake_sleep),
        ):
            # 3 logins dentro de 30s passam sem espera
            for i, ts in enumerate((0.0, 15.0, 30.0), start=1):
                relogio[0] = ts
                await limiter.aguardar_se_necessario(f"u{i}", logger)
            self.assertEqual(relogio[0], 30.0)

            # 4º login aos 45s aguarda até completar 65s desde o 1º login
            relogio[0] = 45.0
            await limiter.aguardar_se_necessario("u4", logger)
            self.assertGreaterEqual(relogio[0], 65.0)

    async def test_webhook_discord_respeita_notificar_apenas_erros(self) -> None:
        logger = MagicMock()
        ok_res = [bot.ResultadoConta(usuario="u1", status="OK", roleta_ok=True, votos_ok=True)]
        err_res = [bot.ResultadoConta(usuario="u1", status="ERRO", detalhe="Login falhou")]

        cfg_so_erros = {
            **bot.DEFAULT_CONFIG,
            "webhook_discord": "https://discord.example/hook",
            "notificar_apenas_erros": True,
        }
        with patch.object(bot, "_post_json") as post_mock:
            enviado_ok = await bot.enviar_webhook_discord(cfg_so_erros, ok_res, 5.0, logger)
            self.assertFalse(enviado_ok)
            post_mock.assert_not_called()

            enviado_err = await bot.enviar_webhook_discord(cfg_so_erros, err_res, 5.0, logger)
            self.assertTrue(enviado_err)
            post_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
