from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_STATUS_PATH = BASE_DIR / "status_contas.json"
LOGS_DIR = BASE_DIR / "logs"
SCREENSHOTS_DIR = BASE_DIR / "screenshots"
PADRAO_VOTAR = re.compile(r"votar\s+agora", re.IGNORECASE)

DEFAULT_CONFIG: dict[str, Any] = {
    "url_base": "https://aureumro.com",
    "prefixo_usuario": "",
    "total_numericas": 0,
    "senha_padrao": "",
    "contas_extras": [],
    "cooldown_votos_horas": 11,
    "votos_esperados": 2,
    "max_tentativas": 2,
    "paralelo": 1,
    "headless": False,
    "navegador": "auto",
    "timeout_ms": 15000,
    "espera_confirmacao_voto_s": 8,
}


@dataclass(frozen=True)
class ContaConfig:
    usuario: str
    senha: str


@dataclass
class ResultadoConta:
    usuario: str
    status: str
    roleta_ok: bool = False
    votos_ok: bool = False
    tentativas: int = 0
    detalhe: str = ""


def configurar_logger() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOGS_DIR / f"bot_{datetime.now().strftime('%Y-%m-%d')}.log"

    logger = logging.getLogger("aureum_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt_console = logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
    fmt_file = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt_console)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt_file)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


def carregar_config(caminho: Path) -> dict[str, Any]:
    if not caminho.exists():
        raise FileNotFoundError(
            f"Arquivo de configuração não encontrado: {caminho}\n"
            "Copie 'config.example.json' para 'config.json' e preencha suas credenciais."
        )

    with caminho.open("r", encoding="utf-8") as f:
        dados = json.load(f)

    config = {**DEFAULT_CONFIG, **dados}
    senha_env = os.environ.get("AUREUM_SENHA")
    if senha_env:
        config["senha_padrao"] = senha_env
    return config


def montar_contas(config: dict[str, Any]) -> list[ContaConfig]:
    contas: list[ContaConfig] = []
    vistas: set[str] = set()

    senha_padrao = str(config.get("senha_padrao", ""))
    prefixo = str(config.get("prefixo_usuario", "")).strip()
    total_numericas = int(config.get("total_numericas", 0))

    if prefixo:
        nomes = [prefixo] + [f"{prefixo}{n}" for n in range(1, total_numericas + 1)]
        for nome in nomes:
            if nome not in vistas:
                contas.append(ContaConfig(usuario=nome, senha=senha_padrao))
                vistas.add(nome)

    for item in config.get("contas_extras", []):
        if isinstance(item, str):
            nome = item.strip()
            senha = senha_padrao
        elif isinstance(item, dict):
            nome = str(item.get("usuario", "")).strip()
            senha = str(item.get("senha") or senha_padrao)
        else:
            continue

        if nome and nome not in vistas:
            contas.append(ContaConfig(usuario=nome, senha=senha))
            vistas.add(nome)

    return contas


def carregar_status(caminho: Path) -> dict[str, Any]:
    if not caminho.exists():
        return {}
    try:
        with caminho.open("r", encoding="utf-8") as f:
            dados = json.load(f)
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}


def salvar_status_atomico(caminho: Path, status: dict[str, Any]) -> None:
    tmp_path = caminho.with_suffix(caminho.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(status, f, indent=4, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, caminho)


def _parse_iso(valor: Any) -> datetime | None:
    if not isinstance(valor, str) or not valor:
        return None
    try:
        return datetime.fromisoformat(valor)
    except ValueError:
        return None


def roleta_concluida_hoje(registro: dict[str, Any] | None, agora: datetime) -> bool:
    if not registro:
        return False
    dt = _parse_iso(registro.get("roleta_em"))
    if dt is None and registro.get("roleta"):
        dt = _parse_iso(registro.get("concluida_em"))
    return dt is not None and dt.date() == agora.date()


def votos_em_cooldown(
    registro: dict[str, Any] | None,
    agora: datetime,
    cooldown_horas: float,
    votos_esperados: int,
) -> bool:
    if not registro:
        return False
    dt = _parse_iso(registro.get("votos_em"))
    if dt is None and int(registro.get("votos_cooldown", 0)) >= votos_esperados:
        dt = _parse_iso(registro.get("concluida_em"))
    if dt is None:
        return False
    return (agora - dt) < timedelta(hours=cooldown_horas)


def tempo_restante_votos(
    registro: dict[str, Any] | None,
    agora: datetime,
    cooldown_horas: float,
    votos_esperados: int,
) -> timedelta | None:
    if not registro:
        return None
    dt = _parse_iso(registro.get("votos_em"))
    if dt is None and int(registro.get("votos_cooldown", 0)) >= votos_esperados:
        dt = _parse_iso(registro.get("concluida_em"))
    if dt is None:
        return None
    restante = timedelta(hours=cooldown_horas) - (agora - dt)
    return restante if restante.total_seconds() > 0 else None


def formatar_timedelta(td: timedelta | None) -> str:
    if td is None:
        return "Disponível"
    total_min = int(td.total_seconds() // 60)
    horas, minutos = divmod(total_min, 60)
    return f"Cooldown ({horas}h{minutos:02d}m)"


def exibir_status_contas(
    contas: list[ContaConfig], status: dict[str, Any], config: dict[str, Any]
) -> None:
    agora = datetime.now()
    cooldown_h = float(config["cooldown_votos_horas"])
    votos_esp = int(config["votos_esperados"])

    print("\n========================================================================")
    print(f" STATUS DAS CONTAS ({agora.strftime('%d/%m/%Y %H:%M:%S')})")
    print("========================================================================")
    print(f"{'CONTA':<20} {'ROLETA HOJE':<16} {'VOTOS':<22} {'ÚLTIMA CONCLUSÃO'}")
    print("------------------------------------------------------------------------")
    for c in contas:
        reg = status.get(c.usuario)
        r_ok = "Feita" if roleta_concluida_hoje(reg, agora) else "Pendente"
        v_txt = formatar_timedelta(tempo_restante_votos(reg, agora, cooldown_h, votos_esp))
        ult_dt = _parse_iso(reg.get("concluida_em")) if reg else None
        ult_txt = ult_dt.strftime("%d/%m %H:%M") if ult_dt else "-"
        print(f"{c.usuario:<20} {r_ok:<16} {v_txt:<22} {ult_txt}")
    print("========================================================================\n")


async def salvar_screenshot_erro(
    page: Page, usuario: str, etapa: str, logger: logging.Logger
) -> Path | None:
    try:
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        caminho = SCREENSHOTS_DIR / f"erro_{usuario}_{etapa}_{ts}.png"
        await page.screenshot(path=str(caminho), full_page=False)
        logger.info("[%s] Screenshot salva em: %s", usuario, caminho.name)
        return caminho
    except Exception:
        return None


async def fechar_abas_extras(context: BrowserContext, pagina_principal: Page) -> None:
    for p in list(context.pages):
        if p != pagina_principal and not p.is_closed():
            try:
                await p.close()
            except Exception:
                pass


async def fazer_login(
    page: Page, conta: ContaConfig, config: dict[str, Any], logger: logging.Logger
) -> None:
    timeout_ms = int(config["timeout_ms"])
    await page.goto(config["url_base"], wait_until="domcontentloaded", timeout=timeout_ms)

    alvo_inicial = page.locator(
        "input[type='password'], a:has-text('Entrar'), button:has-text('Entrar')"
    ).first
    await alvo_inicial.wait_for(state="visible", timeout=timeout_ms)

    campo_senha = page.locator("input[type='password']").first
    if not await campo_senha.is_visible():
        botao_topo = page.locator("a:has-text('Entrar'), button:has-text('Entrar')").first
        await botao_topo.wait_for(state="visible", timeout=timeout_ms)
        await botao_topo.click()
        await campo_senha.wait_for(state="visible", timeout=timeout_ms)

    campo_usuario = page.locator("input[type='text'], input:not([type])").first
    await campo_usuario.wait_for(state="visible", timeout=timeout_ms)
    await campo_usuario.fill(conta.usuario)
    await campo_senha.fill(conta.senha)

    botao_entrar = page.locator("button[type='submit'], button:has-text('ENTRAR')").last
    await botao_entrar.click()

    try:
        await campo_senha.wait_for(state="hidden", timeout=timeout_ms)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            "Falha no login (formulário continuou aberto; verifique usuário/senha ou conexão)."
        ) from exc

    try:
        await page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass

    logger.info("[%s] Login confirmado.", conta.usuario)


async def executar_roleta(
    page: Page, usuario: str, config: dict[str, Any], logger: logging.Logger
) -> bool:
    timeout_ms = int(config["timeout_ms"])
    link_roleta = page.locator("a:has-text('Roleta')").first
    await link_roleta.click(force=True)
    await page.wait_for_selector("#state-rou", state="visible", timeout=timeout_ms)
    await asyncio.sleep(0.8)

    botao_roleta = page.locator("#btn-spin")
    if await botao_roleta.is_visible() and await botao_roleta.is_enabled():
        await botao_roleta.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)
        await botao_roleta.click()
        logger.info("[%s] Roleta girada com sucesso!", usuario)
        await asyncio.sleep(4)
        return True

    logger.info("[%s] Roleta já estava girada hoje.", usuario)
    return True


async def executar_votacao(
    context: BrowserContext,
    page: Page,
    usuario: str,
    config: dict[str, Any],
    logger: logging.Logger,
) -> tuple[bool, int]:
    timeout_ms = int(config["timeout_ms"])
    votos_esperados = int(config["votos_esperados"])
    espera_confirmacao = float(config["espera_confirmacao_voto_s"])

    link_votar = page.locator("a:has-text('Votar')").first
    await link_votar.click(force=True)
    await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except PlaywrightTimeoutError:
        pass

    await asyncio.sleep(1.5)
    await page.mouse.wheel(0, 400)
    await asyncio.sleep(0.8)

    max_cliques = max(4, votos_esperados * 2)
    cliques = 0
    while cliques < max_cliques:
        await page.bring_to_front()
        botoes_disponiveis = page.locator("button, a").filter(has_text=PADRAO_VOTAR)
        if await botoes_disponiveis.count() == 0:
            break

        botao_atual = botoes_disponiveis.first
        await botao_atual.scroll_into_view_if_needed()
        await botao_atual.click(force=True)
        cliques += 1
        logger.info("[%s] Clique disparado no voto disponível (%d)!", usuario, cliques)
        await asyncio.sleep(1.5)
        await fechar_abas_extras(context, page)

    await page.bring_to_front()
    logger.info("[%s] Aguardando confirmação de cooldown na tela...", usuario)
    try:
        await page.wait_for_function(
            """() => {
                const texto = document.body.innerText.toUpperCase();
                return !texto.includes('VOTAR AGORA');
            }""",
            timeout=20000,
        )
    except PlaywrightTimeoutError:
        logger.warning("[%s] Tempo limite de 20s aguardando 'VOTAR AGORA' sumir.", usuario)

    if espera_confirmacao > 0:
        logger.info(
            "[%s] Aguardando %.0fs finais para confirmação...", usuario, espera_confirmacao
        )
        await asyncio.sleep(espera_confirmacao)

    await fechar_abas_extras(context, page)
    texto_pagina = (await page.inner_text("body")).upper()
    cooldowns_na_tela = texto_pagina.count("AGUARDANDO COOLDOWN")

    if "VOTAR AGORA" not in texto_pagina and cooldowns_na_tela >= votos_esperados:
        logger.info(
            "[%s] Confirmado: %d cooldowns ativos na tela!", usuario, cooldowns_na_tela
        )
        return True, cooldowns_na_tela

    logger.warning(
        "[%s] Cooldowns confirmados = %d (esperado >= %d).",
        usuario,
        cooldowns_na_tela,
        votos_esperados,
    )
    return False, cooldowns_na_tela


async def atualizar_registro_status(
    status: dict[str, Any],
    status_path: Path,
    lock: asyncio.Lock,
    usuario: str,
    roleta_ok: bool | None = None,
    votos_ok: bool | None = None,
    votos_cooldown: int | None = None,
) -> None:
    async with lock:
        agora_iso = datetime.now().isoformat()
        reg = dict(status.get(usuario, {}))
        if roleta_ok:
            reg["roleta"] = True
            reg["roleta_em"] = agora_iso
        if votos_ok:
            reg["votos_cooldown"] = votos_cooldown if votos_cooldown is not None else 2
            reg["votos_em"] = agora_iso
        if reg.get("roleta") and (votos_ok or reg.get("votos_em")):
            reg["concluida_em"] = agora_iso
        status[usuario] = reg
        salvar_status_atomico(status_path, status)


async def processar_conta(
    browser: Browser,
    conta: ContaConfig,
    status: dict[str, Any],
    status_path: Path,
    status_lock: asyncio.Lock,
    config: dict[str, Any],
    args: argparse.Namespace,
    logger: logging.Logger,
    tentativa_num: int,
) -> ResultadoConta:
    agora = datetime.now()
    cooldown_h = float(config["cooldown_votos_horas"])
    votos_esp = int(config["votos_esperados"])
    reg_atual = status.get(conta.usuario)

    precisa_roleta = not args.so_votos and (
        args.forcar or not roleta_concluida_hoje(reg_atual, agora)
    )
    precisa_votos = not args.so_roleta and (
        args.forcar or not votos_em_cooldown(reg_atual, agora, cooldown_h, votos_esp)
    )

    if not precisa_roleta and not precisa_votos:
        logger.info(
            "[%s] Pulando: roleta de hoje e cooldown de votos já concluídos.",
            conta.usuario,
        )
        return ResultadoConta(
            usuario=conta.usuario,
            status="PULADA",
            roleta_ok=True,
            votos_ok=True,
            tentativas=0,
            detalhe="Já concluída neste turno",
        )

    logger.info(
        "--- [%s] Iniciando (tentativa %d) | Roleta: %s | Votos: %s ---",
        conta.usuario,
        tentativa_num,
        "Fazer" if precisa_roleta else "OK",
        "Fazer" if precisa_votos else "OK",
    )

    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    page = await context.new_page()
    page.set_default_timeout(int(config["timeout_ms"]))

    roleta_ok = not precisa_roleta
    votos_ok = not precisa_votos
    erros: list[str] = []

    try:
        try:
            await fazer_login(page, conta, config, logger)
        except Exception as erro_login:
            logger.error("[%s] Erro no login: %s", conta.usuario, erro_login)
            await salvar_screenshot_erro(page, conta.usuario, "login", logger)
            return ResultadoConta(
                usuario=conta.usuario,
                status="ERRO",
                roleta_ok=roleta_ok,
                votos_ok=votos_ok,
                tentativas=tentativa_num,
                detalhe=f"Login: {erro_login}",
            )

        if precisa_roleta:
            try:
                roleta_ok = await executar_roleta(page, conta.usuario, config, logger)
                if roleta_ok:
                    await atualizar_registro_status(
                        status, status_path, status_lock, conta.usuario, roleta_ok=True
                    )
            except Exception as erro_roleta:
                logger.error("[%s] Erro na roleta: %s", conta.usuario, erro_roleta)
                await salvar_screenshot_erro(page, conta.usuario, "roleta", logger)
                erros.append(f"Roleta: {erro_roleta}")

        if precisa_votos:
            try:
                votos_ok, qtd_cooldowns = await executar_votacao(
                    context, page, conta.usuario, config, logger
                )
                if votos_ok:
                    await atualizar_registro_status(
                        status,
                        status_path,
                        status_lock,
                        conta.usuario,
                        votos_ok=True,
                        votos_cooldown=qtd_cooldowns,
                    )
                else:
                    await salvar_screenshot_erro(page, conta.usuario, "votos", logger)
                    erros.append(
                        f"Votos incompletos ({qtd_cooldowns}/{votos_esp} cooldowns)"
                    )
            except Exception as erro_voto:
                logger.error("[%s] Erro na votação: %s", conta.usuario, erro_voto)
                await salvar_screenshot_erro(page, conta.usuario, "votos", logger)
                erros.append(f"Votos: {erro_voto}")

        tudo_ok = roleta_ok and votos_ok
        if tudo_ok:
            logger.info("[%s] Conta concluída e salva com sucesso!", conta.usuario)
            return ResultadoConta(
                usuario=conta.usuario,
                status="OK",
                roleta_ok=True,
                votos_ok=True,
                tentativas=tentativa_num,
                detalhe="Concluída",
            )

        status_final = "PARCIAL" if (roleta_ok or votos_ok) else "ERRO"
        return ResultadoConta(
            usuario=conta.usuario,
            status=status_final,
            roleta_ok=roleta_ok,
            votos_ok=votos_ok,
            tentativas=tentativa_num,
            detalhe=" | ".join(erros) if erros else "Pendência não confirmada",
        )
    finally:
        await fechar_abas_extras(context, page)
        await context.close()


def imprimir_resumo(
    resultados: list[ResultadoConta], duracao_s: float, logger: logging.Logger
) -> None:
    linhas = [
        "",
        "==================================================================================",
        f" RESUMO FINAL DA EXECUÇÃO ({duracao_s:.1f}s)",
        "==================================================================================",
        f"{'CONTA':<18} {'STATUS':<10} {'ROLETA':<8} {'VOTOS':<8} {'TENT.':<6} {'DETALHE'}",
        "----------------------------------------------------------------------------------",
    ]
    contadores = {"OK": 0, "PULADA": 0, "PARCIAL": 0, "ERRO": 0}
    for r in resultados:
        contadores[r.status] = contadores.get(r.status, 0) + 1
        r_str = "OK" if r.roleta_ok else "FALHA"
        v_str = "OK" if r.votos_ok else "FALHA"
        linhas.append(
            f"{r.usuario:<18} {r.status:<10} {r_str:<8} {v_str:<8} {r.tentativas:<6} {r.detalhe}"
        )

    linhas.append(
        "----------------------------------------------------------------------------------"
    )
    linhas.append(
        f" Totais -> OK: {contadores['OK']} | Puladas: {contadores['PULADA']} | "
        f"Parciais: {contadores['PARCIAL']} | Erros: {contadores['ERRO']}"
    )
    linhas.append(
        "=================================================================================="
    )
    for linha in linhas:
        logger.info("%s", linha)


async def iniciar_navegador(
    p: Any, headless: bool, navegador: str, logger: logging.Logger
) -> Browser:
    navegador = (navegador or "auto").strip().lower()
    if navegador == "auto":
        tentativas: list[tuple[str, str | None]] = [
            ("Microsoft Edge", "msedge"),
            ("Google Chrome", "chrome"),
            ("Chromium (Playwright)", None),
        ]
    elif navegador == "msedge":
        tentativas = [("Microsoft Edge", "msedge")]
    elif navegador == "chrome":
        tentativas = [("Google Chrome", "chrome")]
    elif navegador == "chromium":
        tentativas = [("Chromium (Playwright)", None)]
    else:
        raise ValueError(
            f"Navegador inválido: '{navegador}'. Use: auto, msedge, chrome ou chromium."
        )

    ultimo_erro: Exception | None = None
    for nome, channel in tentativas:
        try:
            kwargs: dict[str, Any] = {"headless": headless}
            if channel:
                kwargs["channel"] = channel
            browser = await p.chromium.launch(**kwargs)
            logger.info("Navegador iniciado: %s", nome)
            return browser
        except Exception as erro:
            ultimo_erro = erro
            logger.warning(
                "Não foi possível abrir %s (%s). Tentando próximo...", nome, erro
            )

    raise RuntimeError(
        "Nenhum navegador compatível encontrado (Edge, Chrome ou Chromium). "
        "Instale o Microsoft Edge ou Google Chrome neste computador."
    ) from ultimo_erro


async def executar_rotina(args: argparse.Namespace) -> int:
    logger = configurar_logger()
    config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG_PATH
    status_path = DEFAULT_STATUS_PATH

    config = carregar_config(config_path)
    contas = montar_contas(config)
    if not contas:
        logger.error("Nenhuma conta configurada em %s.", config_path)
        return 1

    if args.conta:
        alvo = {c.strip() for c in args.conta}
        contas = [c for c in contas if c.usuario in alvo]
        if not contas:
            logger.error(
                "Nenhuma das contas informadas em --conta foi encontrada na configuração."
            )
            return 1

    status = carregar_status(status_path)
    if args.status:
        exibir_status_contas(contas, status, config)
        return 0

    if args.headless:
        headless = True
    elif args.visivel:
        headless = False
    else:
        headless = bool(config.get("headless", False))

    navegador = args.navegador or str(config.get("navegador", "auto"))
    paralelo = max(
        1, int(args.paralelo if args.paralelo is not None else config.get("paralelo", 1))
    )
    max_tentativas = max(
        1,
        int(
            args.tentativas
            if args.tentativas is not None
            else config.get("max_tentativas", 2)
        ),
    )

    if paralelo > 4:
        logger.warning(
            "Paralelismo %d é alto; recomendável usar entre 1 e 3 para evitar bloqueios.",
            paralelo,
        )

    logger.info(
        "Iniciando AureumBot | Contas: %d | Modo: %s | Navegador: %s | Paralelo: %d | Tentativas máx: %d",
        len(contas),
        "Headless" if headless else "Visível",
        navegador,
        paralelo,
        max_tentativas,
    )

    inicio = time.monotonic()
    status_lock = asyncio.Lock()
    resultados_por_conta: dict[str, ResultadoConta] = {}

    async with async_playwright() as p:
        browser = await iniciar_navegador(
            p, headless=headless, navegador=navegador, logger=logger
        )
        try:
            pendentes = list(contas)
            for rodada in range(1, max_tentativas + 1):
                if not pendentes:
                    break

                if rodada > 1:
                    logger.info(
                        "\n=== Rodada de retentativa %d/%d para %d conta(s): %s ===",
                        rodada,
                        max_tentativas,
                        len(pendentes),
                        ", ".join(c.usuario for c in pendentes),
                    )
                    await asyncio.sleep(5)

                semaforo = asyncio.Semaphore(paralelo)

                async def worker(conta: ContaConfig) -> ResultadoConta:
                    async with semaforo:
                        res = await processar_conta(
                            browser=browser,
                            conta=conta,
                            status=status,
                            status_path=status_path,
                            status_lock=status_lock,
                            config=config,
                            args=args,
                            logger=logger,
                            tentativa_num=rodada,
                        )
                        if paralelo == 1 and res.status != "PULADA":
                            await asyncio.sleep(2)
                        return res

                resultados_rodada = await asyncio.gather(*(worker(c) for c in pendentes))
                proxima_lista: list[ContaConfig] = []
                mapa_contas = {c.usuario: c for c in pendentes}
                for res in resultados_rodada:
                    resultados_por_conta[res.usuario] = res
                    if res.status in ("ERRO", "PARCIAL"):
                        proxima_lista.append(mapa_contas[res.usuario])
                pendentes = proxima_lista
        finally:
            await browser.close()

    resultados_ordenados = [
        resultados_por_conta[c.usuario]
        for c in contas
        if c.usuario in resultados_por_conta
    ]
    imprimir_resumo(resultados_ordenados, time.monotonic() - inicio, logger)
    tem_falhas = any(r.status in ("ERRO", "PARCIAL") for r in resultados_ordenados)
    return 1 if tem_falhas else 0


def criar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AureumBot - Automação de Roleta Diária e Votação no AureumRO."
    )
    modo = parser.add_mutually_exclusive_group()
    modo.add_argument(
        "--headless",
        action="store_true",
        help="Executa o navegador em segundo plano (invisível).",
    )
    modo.add_argument(
        "--visivel",
        action="store_true",
        help="Executa o navegador visível (sobrescreve config.json).",
    )

    tarefa = parser.add_mutually_exclusive_group()
    tarefa.add_argument(
        "--so-roleta", action="store_true", help="Executa apenas a roleta diária."
    )
    tarefa.add_argument(
        "--so-votos", action="store_true", help="Executa apenas a votação."
    )

    parser.add_argument(
        "--conta",
        nargs="+",
        help="Executa apenas as contas especificadas (ex: --conta usuario1 usuario3).",
    )
    parser.add_argument(
        "--forcar",
        action="store_true",
        help="Ignora o histórico/cooldown salvo e executa tudo.",
    )
    parser.add_argument(
        "--paralelo", type=int, help="Número de contas simultâneas (ex: 2 ou 3)."
    )
    parser.add_argument(
        "--tentativas",
        type=int,
        help="Máximo de tentativas por conta em caso de falha.",
    )
    parser.add_argument(
        "--navegador",
        choices=["auto", "msedge", "chrome", "chromium"],
        help="Define o navegador usado (padrão: auto -> Edge/Chrome/Chromium).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Exibe o status atual de todas as contas e encerra.",
    )
    parser.add_argument(
        "--config", type=str, help="Caminho alternativo para o arquivo config.json."
    )
    parser.add_argument(
        "--sem-pausa",
        action="store_true",
        help="Não aguarda ENTER ao finalizar (útil em agendamentos).",
    )
    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = criar_parser()
    args = parser.parse_args()
    codigo = 0
    try:
        codigo = asyncio.run(executar_rotina(args))
    except Exception as erro:
        print(f"\n[ERRO CRÍTICO] {erro}")
        codigo = 1

    if (
        getattr(sys, "frozen", False)
        and not args.sem_pausa
        and not args.status
        and sys.stdin
        and sys.stdin.isatty()
    ):
        try:
            input("\nPressione ENTER para fechar...")
        except EOFError:
            pass

    sys.exit(codigo)


if __name__ == "__main__":
    main()
