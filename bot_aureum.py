from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
PADRAO_TIMER_COOLDOWN = re.compile(r"\b(\d{1,2}):(\d{2}):(\d{2})\b")
PADRAO_RATE_LIMIT = re.compile(
    r"muitas\s+tentativas|too\s+many\s+(attempts|requests)", re.IGNORECASE
)
PADRAO_ERRO_LOGIN_FATAL = re.compile(
    r"usu[áa]rio\s+ou\s+senha\s+incorretos|conta\s+banida|banimento\s+tempor[áa]rio",
    re.IGNORECASE,
)
PADRAO_ERRO_LOGIN_TEMP = re.compile(
    r"sem\s+conex[ãa]o\s+com\s+o\s+servidor|erro\s+no\s+servidor",
    re.IGNORECASE,
)
PADRAO_MINUTOS = re.compile(r"aguard[ae]\s+(\d+)\s*minuto", re.IGNORECASE)
SENHAS_PLACEHOLDER = {"SUA_SENHA_AQUI", "SENHA_ESPECIFICA"}
RECURSOS_BLOQUEADOS_HEADLESS = {"image", "media", "font"}

DEFAULT_CONFIG: dict[str, Any] = {
    "url_base": "https://aureumro.com",
    "prefixo_usuario": "",
    "total_numericas": 0,
    "senha_padrao": "",
    "contas_extras": [],
    "contas_pausadas": [],
    "cooldown_votos_horas": 11,
    "votos_esperados": 2,
    "max_tentativas": 2,
    "paralelo": 1,
    "headless": False,
    "otimizar_headless": True,
    "navegador": "auto",
    "timeout_ms": 15000,
    "timeout_confirmacao_voto_s": 60,
    "espera_confirmacao_voto_s": 4,
    "espera_max_cooldown_curto_s": 180,
    "intervalo_entre_contas_s": 8,
    "espera_rate_limit_s": 65,
    "timezone": "",
    "retencao_dias": 14,
    "webhook_discord": "",
    "notificar_apenas_erros": False,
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
    roleta_ignorada: bool = False
    votos_ignorados: bool = False
    tentativas: int = 0
    detalhe: str = ""


@dataclass(frozen=True)
class ResultadoVotacao:
    ok: bool
    cooldowns: int
    cliques: int = 0
    menor_cooldown_s: int | None = None


def obter_agora(
    config: dict[str, Any] | None = None, logger: logging.Logger | None = None
) -> datetime:
    tz_nome = str((config or {}).get("timezone", "") or "").strip()
    if not tz_nome:
        return datetime.now()
    try:
        return datetime.now(ZoneInfo(tz_nome))
    except ZoneInfoNotFoundError:
        if logger:
            logger.warning(
                "Fuso horário '%s' não encontrado; usando horário local. "
                "(No Windows, instale o pacote 'tzdata'.)",
                tz_nome,
            )
        return datetime.now()


def _normalizar_dt(dt: datetime, referencia: datetime) -> datetime:
    if referencia.tzinfo is not None:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=referencia.tzinfo)
        return dt.astimezone(referencia.tzinfo)
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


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

    if sys.stdout is not None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(fmt_console)
        logger.addHandler(console_handler)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt_file)
    logger.addHandler(file_handler)
    return logger


def limpar_arquivos_antigos(
    diretorio: Path,
    padrao: str,
    retencao_dias: int,
    logger: logging.Logger | None = None,
) -> int:
    if retencao_dias <= 0 or not diretorio.exists():
        return 0

    limite_ts = time.time() - (retencao_dias * 86400)
    removidos = 0
    for arquivo in diretorio.glob(padrao):
        if not arquivo.is_file():
            continue
        try:
            if arquivo.stat().st_mtime < limite_ts:
                arquivo.unlink()
                removidos += 1
        except OSError:
            pass

    if removidos > 0 and logger:
        logger.info(
            "Limpeza automática: %d arquivo(s) antigo(s) removido(s) de %s.",
            removidos,
            diretorio.name,
        )
    return removidos


def carregar_config(caminho: Path) -> dict[str, Any]:
    if not caminho.exists():
        raise FileNotFoundError(
            f"Arquivo de configuração não encontrado: {caminho}\n"
            "Copie 'config.example.json' para 'config.json' e preencha suas credenciais."
        )

    with caminho.open("r", encoding="utf-8") as f:
        dados = json.load(f)

    if not isinstance(dados, dict):
        raise ValueError(f"Arquivo de configuração inválido (esperado objeto JSON): {caminho}")

    config = {**DEFAULT_CONFIG, **dados}
    senha_env = os.environ.get("AUREUM_SENHA")
    if senha_env:
        config["senha_padrao"] = senha_env
    webhook_env = os.environ.get("AUREUM_WEBHOOK_DISCORD")
    if webhook_env:
        config["webhook_discord"] = webhook_env
    return config


def salvar_config_atomico(caminho: Path, config: dict[str, Any]) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = caminho.with_suffix(caminho.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=4, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, caminho)


def validar_config(
    config: dict[str, Any],
    contas: list[ContaConfig],
    validar_credenciais: bool = True,
    logger: logging.Logger | None = None,
) -> None:
    url_base = str(config.get("url_base", "")).strip()
    if not url_base.startswith(("http://", "https://")):
        raise ValueError(f"'url_base' inválida: '{url_base}'. Use uma URL http:// ou https://.")

    if float(config["cooldown_votos_horas"]) <= 0:
        raise ValueError("'cooldown_votos_horas' deve ser maior que zero.")
    if int(config["votos_esperados"]) < 1:
        raise ValueError("'votos_esperados' deve ser maior ou igual a 1.")
    if int(config["timeout_ms"]) < 1000:
        raise ValueError("'timeout_ms' deve ser de pelo menos 1000 ms.")
    if float(config["espera_confirmacao_voto_s"]) < 0:
        raise ValueError("'espera_confirmacao_voto_s' não pode ser negativo.")
    if float(config.get("timeout_confirmacao_voto_s", 60)) < 5:
        raise ValueError("'timeout_confirmacao_voto_s' deve ser de pelo menos 5 segundos.")
    if float(config.get("espera_max_cooldown_curto_s", 180)) < 0:
        raise ValueError("'espera_max_cooldown_curto_s' não pode ser negativo.")
    if float(config.get("intervalo_entre_contas_s", 8)) < 0:
        raise ValueError("'intervalo_entre_contas_s' não pode ser negativo.")
    if float(config.get("espera_rate_limit_s", 65)) < 5:
        raise ValueError("'espera_rate_limit_s' deve ser de pelo menos 5 segundos.")
    if int(config.get("retencao_dias", 14)) < 0:
        raise ValueError("'retencao_dias' não pode ser negativo.")

    if validar_credenciais:
        sem_senha = [c.usuario for c in contas if not c.senha.strip()]
        if sem_senha:
            raise ValueError(
                "Conta(s) sem senha definida: "
                + ", ".join(sem_senha)
                + ". Preencha 'senha_padrao', a senha da conta ou a variável AUREUM_SENHA."
            )

        placeholders = [c.usuario for c in contas if c.senha.strip() in SENHAS_PLACEHOLDER]
        if placeholders and logger:
            logger.warning(
                "Atenção: senha de exemplo detectada na(s) conta(s): %s.",
                ", ".join(placeholders),
            )


def montar_contas(
    config: dict[str, Any], incluir_pausadas: bool = False
) -> list[ContaConfig]:
    contas: list[ContaConfig] = []
    vistas: set[str] = set()
    pausadas = {
        str(u).strip()
        for u in config.get("contas_pausadas", [])
        if isinstance(u, str) and u.strip()
    }

    senha_padrao = str(config.get("senha_padrao", ""))
    prefixo = str(config.get("prefixo_usuario", "")).strip()
    total_numericas = int(config.get("total_numericas", 0))

    if prefixo:
        nomes = [prefixo] + [f"{prefixo}{n}" for n in range(1, total_numericas + 1)]
        for nome in nomes:
            if nome not in vistas and (incluir_pausadas or nome not in pausadas):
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

        if nome and nome not in vistas and (incluir_pausadas or nome not in pausadas):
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
    caminho.parent.mkdir(parents=True, exist_ok=True)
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
    if dt is None:
        return False
    return _normalizar_dt(dt, agora).date() == agora.date()


def votos_em_cooldown(
    registro: dict[str, Any] | None,
    agora: datetime,
    cooldown_horas: float,
    votos_esperados: int,
) -> bool:
    return (
        tempo_restante_votos(registro, agora, cooldown_horas, votos_esperados)
        is not None
    )


def tempo_restante_votos(
    registro: dict[str, Any] | None,
    agora: datetime,
    cooldown_horas: float,
    votos_esperados: int,
) -> timedelta | None:
    if not registro:
        return None
    dt_votos = _parse_iso(registro.get("votos_em"))
    if dt_votos is None and int(registro.get("votos_cooldown", 0)) >= votos_esperados:
        dt_votos = _parse_iso(registro.get("concluida_em"))
    dt_proximo = _parse_iso(registro.get("votos_proximo_em"))

    candidatos: list[datetime] = []
    if dt_votos is not None:
        candidatos.append(_normalizar_dt(dt_votos, agora) + timedelta(hours=cooldown_horas))
    if dt_proximo is not None:
        candidatos.append(_normalizar_dt(dt_proximo, agora))

    if not candidatos:
        return None

    alvo = min(candidatos)
    restante = alvo - agora
    return restante if restante.total_seconds() > 0 else None


def formatar_timedelta(td: timedelta | None) -> str:
    if td is None:
        return "Disponível"
    total_min = int(td.total_seconds() // 60)
    horas, minutos = divmod(total_min, 60)
    return f"Cooldown ({horas}h{minutos:02d}m)"


def calcular_proximo_ciclo_segundos(
    contas: list[ContaConfig],
    status: dict[str, Any],
    config: dict[str, Any],
    args: argparse.Namespace,
    agora: datetime,
) -> int:
    intervalo_min = getattr(args, "intervalo_min", None)
    if intervalo_min is not None and intervalo_min > 0:
        return int(intervalo_min * 60)

    cooldown_h = float(config["cooldown_votos_horas"])
    votos_esp = int(config["votos_esperados"])
    proximos: list[float] = []

    proxima_meia_noite = (agora + timedelta(days=1)).replace(
        hour=0, minute=1, second=0, microsecond=0
    )
    ate_meia_noite = max(60.0, (proxima_meia_noite - agora).total_seconds())

    for c in contas:
        reg = status.get(c.usuario)
        if not args.so_votos:
            if roleta_concluida_hoje(reg, agora):
                proximos.append(ate_meia_noite)
            else:
                proximos.append(0.0)
        if not args.so_roleta:
            restante = tempo_restante_votos(reg, agora, cooldown_h, votos_esp)
            if restante is None:
                proximos.append(0.0)
            else:
                proximos.append(restante.total_seconds() + 60.0)

    if not proximos:
        return 15 * 60

    menor = min(proximos)
    if menor <= 0:
        # Alguma conta continuou pendente após falhar todas as tentativas; aplica backoff de 15 min
        return 15 * 60
    return max(60, int(menor))


def exibir_status_contas(
    contas: list[ContaConfig], status: dict[str, Any], config: dict[str, Any]
) -> None:
    agora = obter_agora(config)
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
        ult_txt = _normalizar_dt(ult_dt, agora).strftime("%d/%m %H:%M") if ult_dt else "-"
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


class ControleRateLimit:
    """Coordena ritmo seguro de login (máx. 3 por minuto) e pausas após 'Muitas tentativas'."""

    def __init__(self, max_logins_por_janela: int = 3, janela_s: float = 65.0) -> None:
        self._bloqueado_ate: float = 0.0
        self._max_logins = max_logins_por_janela
        self._janela_s = janela_s
        self._logins_recentes: list[float] = []
        self._lock = asyncio.Lock()

    async def aguardar_se_necessario(self, usuario: str, logger: logging.Logger) -> None:
        avisou_bloqueio = False
        avisou_janela = False
        while True:
            agora = time.monotonic()
            async with self._lock:
                restante_bloqueio = self._bloqueado_ate - agora
                if restante_bloqueio > 0:
                    espera = restante_bloqueio
                    motivo = "bloqueio"
                else:
                    self._logins_recentes = [
                        t for t in self._logins_recentes if (agora - t) < self._janela_s
                    ]
                    if len(self._logins_recentes) < self._max_logins:
                        self._logins_recentes.append(agora)
                        return
                    espera = self._janela_s - (agora - self._logins_recentes[0])
                    motivo = "janela"

            if motivo == "bloqueio" and not avisou_bloqueio:
                logger.info(
                    "[%s] Aguardando %.0fs de pausa global após limite de tentativas do site...",
                    usuario,
                    espera,
                )
                avisou_bloqueio = True
            elif motivo == "janela" and not avisou_janela:
                logger.info(
                    "[%s] Ritmo seguro de login (máx. %d por minuto): aguardando %.0fs...",
                    usuario,
                    self._max_logins,
                    espera,
                )
                avisou_janela = True

            await asyncio.sleep(min(max(espera, 0.5), 2.0))

    async def registrar_bloqueio(self, segundos: float) -> None:
        async with self._lock:
            novo_ate = time.monotonic() + segundos
            if novo_ate > self._bloqueado_ate:
                self._bloqueado_ate = novo_ate
            self._logins_recentes.clear()


async def fazer_login(
    page: Page,
    conta: ContaConfig,
    config: dict[str, Any],
    logger: logging.Logger,
    rate_limiter: ControleRateLimit | None = None,
) -> None:
    timeout_ms = int(config["timeout_ms"])
    espera_rate_limit = float(config.get("espera_rate_limit_s", 65))
    max_retentativas_rl = 2
    url_base = str(config["url_base"]).rstrip("/")
    url_login = url_base if url_base.endswith("/entrar") else f"{url_base}/entrar/"

    for tentativa_rl in range(max_retentativas_rl + 1):
        if rate_limiter is not None:
            await rate_limiter.aguardar_se_necessario(conta.usuario, logger)

        if tentativa_rl == 0:
            resp = await page.goto(
                url_login, wait_until="domcontentloaded", timeout=timeout_ms
            )
            status_http = getattr(resp, "status", None)
            if isinstance(status_http, int) and status_http >= 400 and url_login != url_base:
                await page.goto(
                    url_base, wait_until="domcontentloaded", timeout=timeout_ms
                )

        alvo_inicial = page.locator(
            "input[type='password'], a:has-text('Entrar'):visible, button:has-text('Entrar'):visible"
        ).first
        await alvo_inicial.wait_for(state="visible", timeout=timeout_ms)

        campo_senha = page.locator("input[type='password']").first
        if not await campo_senha.is_visible():
            botao_topo = page.locator(
                "a:has-text('Entrar'):visible, button:has-text('Entrar'):visible"
            ).first
            await botao_topo.wait_for(state="visible", timeout=timeout_ms)
            await botao_topo.click()
            await campo_senha.wait_for(state="visible", timeout=timeout_ms)

        campo_usuario = page.locator("input[type='text'], input:not([type])").first
        await campo_usuario.wait_for(state="visible", timeout=timeout_ms)
        await campo_usuario.fill(conta.usuario)
        await campo_senha.fill(conta.senha)
        await asyncio.sleep(0.6)

        botao_entrar = page.locator("button[type='submit'], button:has-text('ENTRAR')").last
        await botao_entrar.click()

        limite = time.monotonic() + (timeout_ms / 1000.0)
        rate_limited = False
        logado = False

        while time.monotonic() < limite:
            if not await campo_senha.is_visible():
                logado = True
                break

            try:
                texto_tela = await page.inner_text("body")
            except Exception:
                texto_tela = ""

            if PADRAO_RATE_LIMIT.search(texto_tela):
                match_min = PADRAO_MINUTOS.search(texto_tela)
                espera_s = espera_rate_limit
                if match_min:
                    espera_s = max(espera_s, int(match_min.group(1)) * 60 + 5)

                if tentativa_rl >= max_retentativas_rl:
                    raise RuntimeError(
                        "Limite de tentativas no login persistiu mesmo após aguardar."
                    )

                logger.warning(
                    "[%s] Site exibiu 'Muitas tentativas'. Aguardando %.0fs antes de tentar novamente...",
                    conta.usuario,
                    espera_s,
                )
                if rate_limiter is not None:
                    await rate_limiter.registrar_bloqueio(espera_s)
                await asyncio.sleep(espera_s)
                rate_limited = True
                break

            match_fatal = PADRAO_ERRO_LOGIN_FATAL.search(texto_tela)
            if match_fatal:
                raise RuntimeError(f"Site recusou login: {match_fatal.group(0)}.")

            match_temp = PADRAO_ERRO_LOGIN_TEMP.search(texto_tela)
            if match_temp:
                raise RuntimeError(f"Erro temporário no site: {match_temp.group(0)}.")

            await asyncio.sleep(0.5)

        if logado:
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except PlaywrightTimeoutError:
                pass
            logger.info("[%s] Login confirmado.", conta.usuario)
            return

        if rate_limited:
            continue

        raise RuntimeError(
            "Falha no login (formulário continuou aberto; verifique usuário/senha ou conexão)."
        )


async def executar_roleta(
    page: Page, usuario: str, config: dict[str, Any], logger: logging.Logger
) -> bool:
    timeout_ms = int(config["timeout_ms"])
    url_base = str(config["url_base"]).rstrip("/")
    url_roleta = f"{url_base}/roleta/"
    url_atual = str(getattr(page, "url", "") or "").lower()
    if "/roleta" not in url_atual:
        await page.goto(url_roleta, wait_until="domcontentloaded", timeout=timeout_ms)
    await page.wait_for_selector("#state-rou", state="visible", timeout=timeout_ms)
    await asyncio.sleep(1.0)

    botao_roleta = page.locator("#btn-spin")
    if await botao_roleta.is_visible() and await botao_roleta.is_enabled():
        await botao_roleta.scroll_into_view_if_needed()
        await asyncio.sleep(0.4)
        await botao_roleta.click()
        logger.info("[%s] Roleta girada com sucesso!", usuario)
        await asyncio.sleep(4)
        return True

    logger.info("[%s] Roleta já estava girada hoje.", usuario)
    return True


def _voto_em_andamento(texto_upper: str) -> bool:
    return (
        "AGUARDANDO VOTAÇÃO" in texto_upper
        or "AGUARDANDO VOTACAO" in texto_upper
        or "VOTO CONTABILIZADO" in texto_upper
    )


def _extrair_cooldowns_segundos(texto_pagina: str) -> list[int]:
    """Extrai contadores HH:MM:SS válidos exibidos nos cards de votação."""
    tempos: list[int] = []
    for h_str, m_str, s_str in PADRAO_TIMER_COOLDOWN.findall(texto_pagina):
        hh, mm, ss = int(h_str), int(m_str), int(s_str)
        if 0 <= hh <= 24 and 0 <= mm < 60 and 0 <= ss < 60:
            tempos.append(hh * 3600 + mm * 60 + ss)
    return tempos


def _formatar_segundos_hms(segundos: int) -> str:
    segundos = max(0, int(segundos))
    horas, resto = divmod(segundos, 3600)
    minutos, segs = divmod(resto, 60)
    return f"{horas:02d}:{minutos:02d}:{segs:02d}"


async def executar_votacao(
    context: BrowserContext,
    page: Page,
    usuario: str,
    config: dict[str, Any],
    logger: logging.Logger,
) -> ResultadoVotacao:
    timeout_ms = int(config["timeout_ms"])
    votos_esperados = int(config["votos_esperados"])
    espera_confirmacao = float(config.get("espera_confirmacao_voto_s", 4))
    timeout_confirmacao = float(config.get("timeout_confirmacao_voto_s", 60))
    espera_max_cooldown_curto = float(config.get("espera_max_cooldown_curto_s", 180))

    async def _aguardar_cards_votacao() -> None:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except PlaywrightTimeoutError:
            pass
        try:
            await page.wait_for_function(
                """(esperados) => {
                    const t = document.body.innerText.toUpperCase();
                    const votar = (t.match(/VOTAR\\s+AGORA/g) || []).length;
                    const cd = (t.match(/AGUARDANDO\\s+COOLDOWN/g) || []).length;
                    const andam = (t.match(/AGUARDANDO\\s+VOTA[ÇC][ÃA]O|VOTO\\s+CONTABILIZADO/g) || []).length;
                    return (votar + cd + andam) >= esperados;
                }""",
                arg=votos_esperados,
                timeout=10000,
            )
        except PlaywrightTimeoutError:
            pass
        await asyncio.sleep(1.5)
        await page.mouse.wheel(0, 400)
        await asyncio.sleep(0.8)

    url_base = str(config["url_base"]).rstrip("/")
    url_votar = f"{url_base}/votar/"
    url_atual = str(getattr(page, "url", "") or "").lower()
    if "/votar" not in url_atual:
        await page.goto(url_votar, wait_until="domcontentloaded", timeout=timeout_ms)
    await _aguardar_cards_votacao()

    max_cliques = max(4, votos_esperados * 2)
    cliques = 0

    async def _clicar_votos_disponiveis() -> int:
        nonlocal cliques
        cliques_antes = cliques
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
            # Mantém as abas dos topsites abertas enquanto os votos são contabilizados
            await asyncio.sleep(2.5)
            await page.bring_to_front()
        return cliques - cliques_antes

    await _clicar_votos_disponiveis()

    await page.bring_to_front()
    logger.info(
        "[%s] Aguardando tempo de cooldown aparecer na tela (até %.0fs)...",
        usuario,
        timeout_confirmacao,
    )

    limite = time.monotonic() + timeout_confirmacao
    ultimo_status_log: tuple[int, bool, bool] | None = None
    cooldowns_na_tela = 0
    menor_cooldown_s: int | None = None
    esperas_curtas = 0
    confirmado = False

    while True:
        await page.bring_to_front()
        texto_pagina = (await page.inner_text("body")).upper()
        cooldowns_na_tela = texto_pagina.count("AGUARDANDO COOLDOWN")
        tem_votar = "VOTAR AGORA" in texto_pagina
        em_andamento = _voto_em_andamento(texto_pagina)

        if not tem_votar and not em_andamento and cooldowns_na_tela >= votos_esperados:
            timers = _extrair_cooldowns_segundos(texto_pagina)
            menor_cd = min(timers) if timers else None

            if (
                menor_cd is not None
                and espera_max_cooldown_curto > 0
                and 0 <= menor_cd <= espera_max_cooldown_curto
                and esperas_curtas < votos_esperados
                and cliques < max_cliques
            ):
                esperas_curtas += 1
                logger.info(
                    "[%s] Cooldown prestes a expirar (%s). Aguardando liberar para votar...",
                    usuario,
                    _formatar_segundos_hms(menor_cd),
                )
                alvo_espera = time.monotonic() + menor_cd + 3.0
                liberou = False
                while time.monotonic() < alvo_espera:
                    await asyncio.sleep(min(2.0, max(0.5, alvo_espera - time.monotonic())))
                    await page.bring_to_front()
                    if "VOTAR AGORA" in (await page.inner_text("body")).upper():
                        liberou = True
                        break

                if not liberou:
                    logger.info(
                        "[%s] Recarregando página de votação após zerar cooldown curto...",
                        usuario,
                    )
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                        await _aguardar_cards_votacao()
                    except Exception as erro_reload:
                        logger.warning(
                            "[%s] Aviso ao recarregar página de votação: %s",
                            usuario,
                            erro_reload,
                        )

                novos_cliques = await _clicar_votos_disponiveis()
                if novos_cliques > 0:
                    limite = time.monotonic() + timeout_confirmacao
                    ultimo_status_log = None
                continue

            menor_cooldown_s = menor_cd
            confirmado = True
            break

        if time.monotonic() >= limite:
            timers = _extrair_cooldowns_segundos(texto_pagina)
            menor_cooldown_s = min(timers) if timers else None
            break

        # Se um botão voltar para 'VOTAR AGORA' durante a espera, tenta clicar novamente
        if tem_votar and cliques < max_cliques:
            await _clicar_votos_disponiveis()
            continue

        estado_atual = (cooldowns_na_tela, tem_votar, em_andamento)
        if estado_atual != ultimo_status_log:
            detalhe_prog = " | contabilizando voto..." if em_andamento else ""
            logger.info(
                "[%s] Aguardando cooldown dos votos (%d/%d confirmados%s)...",
                usuario,
                cooldowns_na_tela,
                votos_esperados,
                detalhe_prog,
            )
            ultimo_status_log = estado_atual

        await asyncio.sleep(1.5)

    if confirmado and cliques > 0 and espera_confirmacao > 0:
        logger.info(
            "[%s] Cooldowns exibidos (%d/%d). Aguardando %.0fs finais antes de fechar...",
            usuario,
            cooldowns_na_tela,
            votos_esperados,
            espera_confirmacao,
        )
        await asyncio.sleep(espera_confirmacao)

    await fechar_abas_extras(context, page)

    if confirmado:
        if cliques == 0 and menor_cooldown_s is not None:
            logger.info(
                "[%s] Todos os %d votos já estavam em cooldown no site (menor restante: %s).",
                usuario,
                cooldowns_na_tela,
                _formatar_segundos_hms(menor_cooldown_s),
            )
        elif menor_cooldown_s is not None:
            logger.info(
                "[%s] Confirmado: %d cooldowns ativos na tela (menor restante: %s)!",
                usuario,
                cooldowns_na_tela,
                _formatar_segundos_hms(menor_cooldown_s),
            )
        else:
            logger.info(
                "[%s] Confirmado: %d cooldowns ativos na tela!",
                usuario,
                cooldowns_na_tela,
            )
        return ResultadoVotacao(
            ok=True,
            cooldowns=cooldowns_na_tela,
            cliques=cliques,
            menor_cooldown_s=menor_cooldown_s,
        )

    logger.warning(
        "[%s] Tempo limite de %.0fs atingido: cooldowns confirmados = %d (esperado >= %d).",
        usuario,
        timeout_confirmacao,
        cooldowns_na_tela,
        votos_esperados,
    )
    return ResultadoVotacao(
        ok=False,
        cooldowns=cooldowns_na_tela,
        cliques=cliques,
        menor_cooldown_s=menor_cooldown_s,
    )


async def atualizar_registro_status(
    status: dict[str, Any],
    status_path: Path,
    lock: asyncio.Lock,
    usuario: str,
    roleta_ok: bool | None = None,
    votos_ok: bool | None = None,
    votos_cooldown: int | None = None,
    menor_cooldown_s: int | None = None,
    cooldown_votos_horas: float | None = None,
    agora: datetime | None = None,
) -> None:
    async with lock:
        agora_ref = agora or datetime.now()
        agora_iso = agora_ref.isoformat()
        reg = dict(status.get(usuario, {}))
        if roleta_ok:
            reg["roleta"] = True
            reg["roleta_em"] = agora_iso
        if votos_ok:
            reg["votos_cooldown"] = votos_cooldown if votos_cooldown is not None else 2
            reg["votos_em"] = agora_iso
            if menor_cooldown_s is not None and menor_cooldown_s >= 0:
                limite_site = agora_ref + timedelta(seconds=menor_cooldown_s)
                if cooldown_votos_horas is not None:
                    limite_cfg = agora_ref + timedelta(hours=cooldown_votos_horas)
                    proximo_dt = min(limite_cfg, limite_site)
                else:
                    proximo_dt = limite_site
                reg["votos_proximo_em"] = proximo_dt.isoformat()
            else:
                reg.pop("votos_proximo_em", None)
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
    headless: bool = False,
    rate_limiter: ControleRateLimit | None = None,
) -> ResultadoConta:
    agora = obter_agora(config)
    cooldown_h = float(config["cooldown_votos_horas"])
    votos_esp = int(config["votos_esperados"])
    espera_cd_curto = float(config.get("espera_max_cooldown_curto_s", 180))
    reg_atual = status.get(conta.usuario)

    precisa_roleta = not args.so_votos and (
        args.forcar or not roleta_concluida_hoje(reg_atual, agora)
    )
    restante_votos = tempo_restante_votos(reg_atual, agora, cooldown_h, votos_esp)
    voto_liberado_ou_iminente = restante_votos is None or (
        espera_cd_curto > 0 and restante_votos.total_seconds() <= espera_cd_curto
    )
    precisa_votos = not args.so_roleta and (args.forcar or voto_liberado_ou_iminente)

    if not precisa_roleta and not precisa_votos:
        detalhe_pulo = "Já concluída neste turno"
        if restante_votos is not None:
            hms = _formatar_segundos_hms(int(restante_votos.total_seconds()))
            logger.info(
                "[%s] Pulando: roleta de hoje concluída e próximo voto em %s.",
                conta.usuario,
                hms,
            )
            detalhe_pulo = f"Próximo voto em {hms}"
        else:
            logger.info(
                "[%s] Pulando: roleta de hoje e cooldown de votos já concluídos.",
                conta.usuario,
            )
        return ResultadoConta(
            usuario=conta.usuario,
            status="PULADA",
            roleta_ok=True,
            votos_ok=True,
            roleta_ignorada=args.so_votos,
            votos_ignorados=args.so_roleta,
            tentativas=0,
            detalhe=detalhe_pulo,
        )

    logger.info(
        "--- [%s] Iniciando (tentativa %d) | Roleta: %s | Votos: %s ---",
        conta.usuario,
        tentativa_num,
        "Ignorada" if args.so_votos else ("Fazer" if precisa_roleta else "OK"),
        "Ignorados" if args.so_roleta else ("Fazer" if precisa_votos else "OK"),
    )

    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    if headless and config.get("otimizar_headless", True):
        async def _bloquear_recursos(route: Any) -> None:
            if route.request.resource_type in RECURSOS_BLOQUEADOS_HEADLESS:
                await route.abort()
            else:
                await route.continue_()

        await context.route("**/*", _bloquear_recursos)

    page = await context.new_page()
    page.set_default_timeout(int(config["timeout_ms"]))

    roleta_ok = not precisa_roleta
    votos_ok = not precisa_votos
    res_voto: ResultadoVotacao | None = None
    erros: list[str] = []

    try:
        try:
            await fazer_login(page, conta, config, logger, rate_limiter=rate_limiter)
        except Exception as erro_login:
            logger.error("[%s] Erro no login: %s", conta.usuario, erro_login)
            await salvar_screenshot_erro(page, conta.usuario, "login", logger)
            return ResultadoConta(
                usuario=conta.usuario,
                status="ERRO",
                roleta_ok=roleta_ok,
                votos_ok=votos_ok,
                roleta_ignorada=args.so_votos,
                votos_ignorados=args.so_roleta,
                tentativas=tentativa_num,
                detalhe=f"Login: {erro_login}",
            )

        if precisa_roleta:
            try:
                roleta_ok = await executar_roleta(page, conta.usuario, config, logger)
                if roleta_ok:
                    await atualizar_registro_status(
                        status,
                        status_path,
                        status_lock,
                        conta.usuario,
                        roleta_ok=True,
                        agora=obter_agora(config),
                    )
            except Exception as erro_roleta:
                logger.error("[%s] Erro na roleta: %s", conta.usuario, erro_roleta)
                await salvar_screenshot_erro(page, conta.usuario, "roleta", logger)
                erros.append(f"Roleta: {erro_roleta}")

        if precisa_votos:
            try:
                res_voto = await executar_votacao(
                    context, page, conta.usuario, config, logger
                )
                votos_ok = res_voto.ok
                qtd_cooldowns = res_voto.cooldowns
                if votos_ok:
                    await atualizar_registro_status(
                        status,
                        status_path,
                        status_lock,
                        conta.usuario,
                        votos_ok=True,
                        votos_cooldown=qtd_cooldowns,
                        menor_cooldown_s=res_voto.menor_cooldown_s,
                        cooldown_votos_horas=cooldown_h,
                        agora=obter_agora(config),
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
            detalhe_ok = "Concluída"
            if precisa_votos and res_voto is not None:
                if res_voto.cliques == 0 and res_voto.menor_cooldown_s is not None:
                    detalhe_ok = (
                        "Já em cooldown no site "
                        f"({_formatar_segundos_hms(res_voto.menor_cooldown_s)})"
                    )
                elif (
                    res_voto.menor_cooldown_s is not None
                    and res_voto.menor_cooldown_s < (cooldown_h * 3600 - 60)
                ):
                    detalhe_ok = (
                        "Concluída "
                        f"(próximo voto em {_formatar_segundos_hms(res_voto.menor_cooldown_s)})"
                    )
            logger.info("[%s] Conta concluída e salva com sucesso!", conta.usuario)
            return ResultadoConta(
                usuario=conta.usuario,
                status="OK",
                roleta_ok=True,
                votos_ok=True,
                roleta_ignorada=args.so_votos,
                votos_ignorados=args.so_roleta,
                tentativas=tentativa_num,
                detalhe=detalhe_ok,
            )

        alguma_executada_ok = (precisa_roleta and roleta_ok) or (precisa_votos and votos_ok)
        status_final = "PARCIAL" if alguma_executada_ok else "ERRO"
        return ResultadoConta(
            usuario=conta.usuario,
            status=status_final,
            roleta_ok=roleta_ok,
            votos_ok=votos_ok,
            roleta_ignorada=args.so_votos,
            votos_ignorados=args.so_roleta,
            tentativas=tentativa_num,
            detalhe=" | ".join(erros) if erros else "Pendência não confirmada",
        )
    finally:
        try:
            await fechar_abas_extras(context, page)
        except Exception:
            pass
        try:
            await context.close()
        except Exception as erro_close:
            logger.warning("[%s] Aviso ao fechar contexto: %s", conta.usuario, erro_close)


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
        r_str = "-" if r.roleta_ignorada else ("OK" if r.roleta_ok else "FALHA")
        v_str = "-" if r.votos_ignorados else ("OK" if r.votos_ok else "FALHA")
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


def _post_json(url: str, payload: dict[str, Any], timeout: float = 10.0) -> None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "AureumVoter/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout):
        pass


async def enviar_webhook_discord(
    config: dict[str, Any],
    resultados: list[ResultadoConta],
    duracao_s: float,
    logger: logging.Logger,
) -> bool:
    webhook_url = str(config.get("webhook_discord", "") or "").strip()
    if not webhook_url:
        return False

    contadores = {"OK": 0, "PULADA": 0, "PARCIAL": 0, "ERRO": 0}
    falhas: list[str] = []
    for r in resultados:
        contadores[r.status] = contadores.get(r.status, 0) + 1
        if r.status in ("ERRO", "PARCIAL"):
            falhas.append(f"- `{r.usuario}` ({r.status}): {r.detalhe}")

    tem_falhas = bool(falhas)
    if bool(config.get("notificar_apenas_erros", False)) and not tem_falhas:
        return False

    if contadores["ERRO"] > 0:
        cor = 0xE74C3C
    elif contadores["PARCIAL"] > 0:
        cor = 0xF1C40F
    else:
        cor = 0x2ECC71

    descricao = (
        f"**OK:** {contadores['OK']} | **Puladas:** {contadores['PULADA']} | "
        f"**Parciais:** {contadores['PARCIAL']} | **Erros:** {contadores['ERRO']}\n"
        f"**Duração:** {duracao_s:.1f}s"
    )
    if falhas:
        bloco_falhas = "\n".join(falhas)
        if len(bloco_falhas) > 1500:
            bloco_falhas = bloco_falhas[:1497] + "..."
        descricao += f"\n\n**Pendências:**\n{bloco_falhas}"

    payload = {
        "embeds": [
            {
                "title": "AureumVoter — Resumo da Execução",
                "description": descricao,
                "color": cor,
            }
        ]
    }
    try:
        await asyncio.to_thread(_post_json, webhook_url, payload)
        logger.info("Notificação enviada ao webhook Discord.")
        return True
    except Exception as erro:
        logger.warning("Não foi possível enviar notificação ao Discord: %s", erro)
        return False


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


async def executar_ciclo(
    contas: list[ContaConfig],
    status: dict[str, Any],
    status_path: Path,
    config: dict[str, Any],
    args: argparse.Namespace,
    headless: bool,
    navegador: str,
    paralelo: int,
    max_tentativas: int,
    logger: logging.Logger,
) -> int:
    inicio = time.monotonic()
    status_lock = asyncio.Lock()
    rate_limiter = ControleRateLimit()
    intervalo_entre_contas = float(config.get("intervalo_entre_contas_s", 8))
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
                    espera_rodada = max(10.0, intervalo_entre_contas)
                    logger.info(
                        "\n=== Rodada de retentativa %d/%d para %d conta(s): %s (aguardando %.0fs) ===",
                        rodada,
                        max_tentativas,
                        len(pendentes),
                        ", ".join(c.usuario for c in pendentes),
                        espera_rodada,
                    )
                    await asyncio.sleep(espera_rodada)

                semaforo = asyncio.Semaphore(paralelo)
                total_rodada = len(pendentes)

                async def worker(indice: int, conta: ContaConfig) -> ResultadoConta:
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
                            headless=headless,
                            rate_limiter=rate_limiter,
                        )
                        if (
                            res.status != "PULADA"
                            and intervalo_entre_contas > 0
                            and indice < total_rodada - 1
                        ):
                            logger.info(
                                "Aguardando %.0fs antes da próxima conta para evitar bloqueio do site...",
                                intervalo_entre_contas,
                            )
                            await asyncio.sleep(intervalo_entre_contas)
                        return res

                resultados_rodada = await asyncio.gather(
                    *(worker(i, c) for i, c in enumerate(pendentes))
                )
                proxima_lista: list[ContaConfig] = []
                mapa_contas = {c.usuario: c for c in pendentes}
                for res in resultados_rodada:
                    resultados_por_conta[res.usuario] = res
                    if res.status in ("ERRO", "PARCIAL"):
                        proxima_lista.append(mapa_contas[res.usuario])
                pendentes = proxima_lista
        finally:
            try:
                await browser.close()
            except Exception as erro_close:
                logger.warning("Aviso ao fechar navegador: %s", erro_close)

    duracao_s = time.monotonic() - inicio
    resultados_ordenados = [
        resultados_por_conta[c.usuario]
        for c in contas
        if c.usuario in resultados_por_conta
    ]
    imprimir_resumo(resultados_ordenados, duracao_s, logger)
    await enviar_webhook_discord(config, resultados_ordenados, duracao_s, logger)
    tem_falhas = any(r.status in ("ERRO", "PARCIAL") for r in resultados_ordenados)
    return 1 if tem_falhas else 0


async def executar_rotina(args: argparse.Namespace) -> int:
    logger = configurar_logger()
    config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG_PATH
    status_path = (
        Path(args.status_file).resolve()
        if getattr(args, "status_file", None)
        else DEFAULT_STATUS_PATH
    )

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

    validar_config(config, contas, validar_credenciais=not args.status, logger=logger)
    obter_agora(config, logger=logger)

    retencao_dias = int(config.get("retencao_dias", 14))
    limpar_arquivos_antigos(LOGS_DIR, "bot_*.log", retencao_dias, logger)
    limpar_arquivos_antigos(SCREENSHOTS_DIR, "erro_*.png", retencao_dias, logger)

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

    if not getattr(args, "loop", False):
        return await executar_ciclo(
            contas=contas,
            status=status,
            status_path=status_path,
            config=config,
            args=args,
            headless=headless,
            navegador=navegador,
            paralelo=paralelo,
            max_tentativas=max_tentativas,
            logger=logger,
        )

    ciclo = 0
    while True:
        ciclo += 1
        logger.info("\n================ CICLO CONTINUO #%d ================", ciclo)
        status = carregar_status(status_path)
        await executar_ciclo(
            contas=contas,
            status=status,
            status_path=status_path,
            config=config,
            args=args,
            headless=headless,
            navegador=navegador,
            paralelo=paralelo,
            max_tentativas=max_tentativas,
            logger=logger,
        )
        agora = obter_agora(config)
        espera_s = calcular_proximo_ciclo_segundos(contas, status, config, args, agora)
        proximo_dt = agora + timedelta(seconds=espera_s)
        logger.info(
            "Modo --loop: próximo ciclo em %s (às %s). Pressione Ctrl+C para encerrar.",
            formatar_timedelta(timedelta(seconds=espera_s)).replace("Cooldown ", ""),
            proximo_dt.strftime("%d/%m %H:%M"),
        )
        try:
            await asyncio.sleep(espera_s)
        except asyncio.CancelledError:
            return 0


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
        "--status-file",
        type=str,
        help="Caminho alternativo para o arquivo status_contas.json.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Executa continuamente aguardando o próximo cooldown/reset.",
    )
    parser.add_argument(
        "--intervalo-min",
        type=int,
        help="Intervalo fixo em minutos entre ciclos quando usado com --loop.",
    )
    parser.add_argument(
        "--sem-pausa",
        action="store_true",
        help="Não aguarda ENTER ao finalizar (útil em agendamentos).",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Abre o painel web local para gerenciar contas, agendamento e logs.",
    )
    parser.add_argument(
        "--porta",
        type=int,
        default=8765,
        help="Porta local usada pelo painel web (--ui). Padrão: 8765.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Não abre o navegador automaticamente ao iniciar o painel (--ui).",
    )
    return parser


def main() -> None:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = criar_parser()
    args = parser.parse_args()

    abrir_ui = args.ui or (getattr(sys, "frozen", False) and len(sys.argv) == 1)
    if abrir_ui:
        from web_ui import iniciar_painel

        config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG_PATH
        status_path = (
            Path(args.status_file).resolve()
            if getattr(args, "status_file", None)
            else DEFAULT_STATUS_PATH
        )
        iniciar_painel(
            config_path=config_path,
            status_path=status_path,
            porta=args.porta,
            abrir_navegador=not args.no_browser,
        )
        sys.exit(0)

    codigo = 0
    try:
        codigo = asyncio.run(executar_rotina(args))
    except KeyboardInterrupt:
        if sys.stdout is not None:
            print("\n[ENCERRADO] Execução interrompida pelo usuário.")
        codigo = 0
    except Exception as erro:
        if sys.stdout is not None:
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
