(() => {
    const state = {
        data: null,
        schedule: null,
        selected: new Set(),
        runTargetAccounts: null,
        eventSource: null,
    };

    const $ = (sel) => document.querySelector(sel);
    const $$ = (sel) => Array.from(document.querySelectorAll(sel));

    function escapeHtml(text) {
        return String(text)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    function showToast(message, type = "ok") {
        const stack = $("#toast-stack");
        const el = document.createElement("div");
        el.className = `toast ${type}`;
        el.textContent = message;
        stack.appendChild(el);
        setTimeout(() => el.remove(), 4200);
    }

    async function api(url, options = {}) {
        const opts = {
            headers: { "Content-Type": "application/json" },
            ...options,
        };
        let res;
        try {
            res = await fetch(url, opts);
        } catch (_) {
            throw new Error(
                "Sem conexão com o painel local. Verifique se o AureumVoter ainda está aberto."
            );
        }
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(body.erro || `Erro HTTP ${res.status}`);
        }
        return body;
    }

    function openModal(id) {
        const el = document.getElementById(id);
        if (el) el.classList.add("open");
    }

    function closeModal(id) {
        const el = document.getElementById(id);
        if (el) el.classList.remove("open");
    }

    function switchTab(tabName) {
        $$(".tab-btn").forEach((btn) => {
            const active = btn.dataset.tab === tabName;
            btn.classList.toggle("active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
        });
        $$(".tab-panel").forEach((panel) => {
            panel.classList.toggle("active", panel.id === `tab-${tabName}`);
        });
        if (tabName === "logs") {
            loadScreenshots();
        }
        if (tabName === "agendamento") {
            loadSchedule();
        }
    }

    function updateSchedulePreview(timeStr) {
        const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec((timeStr || "").trim());
        if (!match) return;
        const h1 = parseInt(match[1], 10);
        const m = match[2];
        const h2 = (h1 + 12) % 24;
        $("#sched-preview-1").textContent = `${String(h1).padStart(2, "0")}:${m}`;
        $("#sched-preview-2").textContent = `${String(h2).padStart(2, "0")}:${m}`;
    }

    function renderState() {
        const data = state.data;
        if (!data) return;

        $("#header-clock").textContent = `Atualizado em ${data.agora}`;

        const running = data.execucao.executando;
        const indicator = $("#run-indicator");
        indicator.classList.toggle("running", running);
        $("#run-indicator-text").textContent = running
            ? "Executando..."
            : data.execucao.ultima_execucao
              ? `Última: ${data.execucao.ultima_execucao}`
              : "Pronto";
        $("#btn-open-run").disabled = running;

        const banner = $("#setup-banner");
        const contasSemSenha = data.contas.filter((c) => !c.pausada && !c.tem_senha);
        if (!data.config_existe) {
            banner.textContent =
                "Primeira execução: adicione suas contas e defina a senha padrão em Configurações para criar o config.json automaticamente.";
            banner.classList.remove("hidden");
        } else if (contasSemSenha.length > 0) {
            banner.textContent = `Atenção: ${contasSemSenha.length} conta(s) ativa(s) sem senha definida. Defina uma senha padrão em Configurações ou edite a conta.`;
            banner.classList.remove("hidden");
        } else {
            banner.classList.add("hidden");
        }

        const ativas = data.contas.filter((c) => !c.pausada);
        const pausadas = data.contas.length - ativas.length;
        const roletasFeitas = ativas.filter((c) => c.roleta_feita).length;
        const votosDisp = ativas.filter((c) => c.votos_disponivel).length;

        $("#stat-total").textContent = String(ativas.length);
        $("#stat-paused-meta").textContent =
            pausadas === 1 ? "1 pausada" : `${pausadas} pausadas`;
        $("#stat-roleta").textContent = `${roletasFeitas}/${ativas.length}`;
        $("#stat-votos").textContent = String(votosDisp);

        // Keep selection valid
        const validUsers = new Set(data.contas.map((c) => c.usuario));
        for (const u of Array.from(state.selected)) {
            if (!validUsers.has(u)) state.selected.delete(u);
        }

        renderAccountsTable();
        populateSettingsForm();
    }

    function renderAccountsTable() {
        const data = state.data;
        if (!data) return;

        const filtro = ($("#account-search").value || "").trim().toLowerCase();
        const contas = data.contas.filter((c) =>
            c.usuario.toLowerCase().includes(filtro)
        );
        const tbody = $("#accounts-tbody");

        if (contas.length === 0) {
            const msg =
                data.contas.length === 0
                    ? `<div class="empty-state">
                           <h3>Nenhuma conta cadastrada</h3>
                           <p>Cadastre suas contas uma única vez e ative o agendamento de 12h em 12h.</p>
                           <button class="btn btn-primary" id="btn-empty-add">+ Cadastrar primeira conta</button>
                       </div>`
                    : `<div class="empty-state">
                           <h3>Nenhum resultado</h3>
                           <p>Nenhuma conta corresponde ao filtro "${escapeHtml(filtro)}".</p>
                       </div>`;
            tbody.innerHTML = `<tr><td colspan="6">${msg}</td></tr>`;
            const emptyBtn = $("#btn-empty-add");
            if (emptyBtn) {
                emptyBtn.addEventListener("click", () => openModal("modal-add-account"));
            }
            updateSelectedButton();
            return;
        }

        tbody.innerHTML = contas
            .map((c) => {
                const checked = state.selected.has(c.usuario) ? "checked" : "";
                const roletaBadge = c.pausada
                    ? '<span class="badge badge-muted">Pausada</span>'
                    : c.roleta_feita
                      ? '<span class="badge badge-ok">Feita</span>'
                      : '<span class="badge badge-err">Pendente</span>';
                const votosBadge = c.pausada
                    ? '<span class="badge badge-muted">Pausada</span>'
                    : c.votos_disponivel
                      ? '<span class="badge badge-ok">Disponível</span>'
                      : `<span class="badge badge-warn">${escapeHtml(c.votos_texto)}</span>`;
                const senhaSub = !c.tem_senha
                    ? "Sem senha definida"
                    : c.usa_senha_padrao
                      ? "Senha padrão"
                      : "Senha individual";

                return `
                    <tr class="${c.pausada ? "row-paused" : ""}">
                        <td>
                            <input type="checkbox" class="row-check" data-user="${escapeHtml(c.usuario)}" ${checked}>
                        </td>
                        <td>
                            <span class="account-name">${escapeHtml(c.usuario)}</span>
                            <span class="account-sub">${escapeHtml(senhaSub)}</span>
                        </td>
                        <td>${roletaBadge}</td>
                        <td>${votosBadge}</td>
                        <td>${escapeHtml(c.ultima_conclusao)}</td>
                        <td>
                            <div class="row-actions">
                                <button class="btn btn-sm" data-action="run" data-user="${escapeHtml(c.usuario)}" ${c.pausada || state.data.execucao.executando ? "disabled" : ""}>Rodar</button>
                                <button class="btn btn-sm" data-action="edit" data-user="${escapeHtml(c.usuario)}">Editar</button>
                                <button class="btn btn-sm" data-action="toggle" data-user="${escapeHtml(c.usuario)}" data-paused="${c.pausada ? "1" : "0"}">${c.pausada ? "Ativar" : "Pausar"}</button>
                                <button class="btn btn-sm btn-danger" data-action="delete" data-user="${escapeHtml(c.usuario)}">Excluir</button>
                            </div>
                        </td>
                    </tr>
                `;
            })
            .join("");

        $$(".row-check").forEach((cb) => {
            cb.addEventListener("change", (e) => {
                const user = e.target.dataset.user;
                if (e.target.checked) state.selected.add(user);
                else state.selected.delete(user);
                updateSelectedButton();
            });
        });

        $$("[data-action]").forEach((btn) => {
            btn.addEventListener("click", handleRowAction);
        });

        updateSelectedButton();
    }

    function updateSelectedButton() {
        const count = state.selected.size;
        const btn = $("#btn-run-selected");
        btn.textContent = `Executar Selecionadas (${count})`;
        btn.disabled = count === 0 || (state.data && state.data.execucao.executando);
        const allChecks = $$(".row-check");
        $("#select-all-accounts").checked =
            allChecks.length > 0 && allChecks.every((cb) => cb.checked);
    }

    async function handleRowAction(e) {
        const btn = e.currentTarget;
        const action = btn.dataset.action;
        const user = btn.dataset.user;

        if (action === "run") {
            openRunModal([user]);
        } else if (action === "edit") {
            const conta = state.data.contas.find((c) => c.usuario === user);
            if (!conta) return;
            $("#edit-usuario").value = user;
            $("#edit-usuario-view").value = user;
            $("#edit-usar-padrao").checked = conta.usa_senha_padrao;
            $("#edit-senha").value = "";
            $("#edit-senha-wrap").style.display = conta.usa_senha_padrao ? "none" : "flex";
            openModal("modal-edit-account");
        } else if (action === "toggle") {
            const pausadaAtual = btn.dataset.paused === "1";
            try {
                await api(`/api/accounts/${encodeURIComponent(user)}`, {
                    method: "PUT",
                    body: JSON.stringify({ pausada: !pausadaAtual }),
                });
                showToast(
                    pausadaAtual ? `Conta ${user} reativada.` : `Conta ${user} pausada.`
                );
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        } else if (action === "delete") {
            if (!window.confirm(`Excluir a conta "${user}" da configuração?`)) return;
            try {
                await api(`/api/accounts/${encodeURIComponent(user)}`, {
                    method: "DELETE",
                });
                state.selected.delete(user);
                showToast(`Conta ${user} excluída.`);
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        }
    }

    function openRunModal(targetAccounts) {
        state.runTargetAccounts = targetAccounts;
        const cfg = state.data?.config || {};
        $("#run-headless").checked = Boolean(cfg.headless);
        $("#run-forcar").checked = false;
        $("#run-modo").value = "tudo";
        $("#run-scope-desc").textContent = targetAccounts
            ? `Contas selecionadas (${targetAccounts.length}): ${targetAccounts.join(", ")}`
            : "Todas as contas ativas configuradas.";
        openModal("modal-run");
    }

    function populateSettingsForm() {
        const cfg = state.data?.config;
        if (!cfg) return;

        $("#config-path-label").textContent = state.data.config_path;
        $("#cfg-url-base").value = cfg.url_base || "";
        $("#cfg-senha-padrao").value = "";
        $("#cfg-senha-padrao").disabled = Boolean(cfg.senha_por_env);
        $("#cfg-senha-hint").textContent = cfg.senha_por_env
            ? "Definida pela variável de ambiente AUREUM_SENHA."
            : cfg.tem_senha_padrao
              ? "Uma senha padrão já está salva. Preencha apenas se quiser trocar."
              : "Nenhuma senha padrão definida ainda.";

        $("#cfg-navegador").value = cfg.navegador || "auto";
        $("#cfg-paralelo").value = cfg.paralelo ?? 1;
        $("#cfg-tentativas").value = cfg.max_tentativas ?? 2;
        $("#cfg-timeout").value = cfg.timeout_ms ?? 15000;
        $("#cfg-headless").checked = Boolean(cfg.headless);
        $("#cfg-otimizar-headless").checked = Boolean(cfg.otimizar_headless);
        $("#cfg-cooldown").value = cfg.cooldown_votos_horas ?? 11;
        $("#cfg-votos-esp").value = cfg.votos_esperados ?? 2;
        $("#cfg-timeout-voto").value = cfg.timeout_confirmacao_voto_s ?? 60;
        $("#cfg-espera-voto").value = cfg.espera_confirmacao_voto_s ?? 4;
        $("#cfg-intervalo-contas").value = cfg.intervalo_entre_contas_s ?? 8;
        $("#cfg-espera-rate-limit").value = cfg.espera_rate_limit_s ?? 65;
        $("#cfg-timezone").value = cfg.timezone || "";
        $("#cfg-retencao").value = cfg.retencao_dias ?? 14;
        $("#cfg-webhook").value = cfg.webhook_discord || "";
        $("#cfg-webhook").disabled = Boolean(cfg.webhook_por_env);
        $("#cfg-notificar-erros").checked = Boolean(cfg.notificar_apenas_erros);
    }

    function renderSchedule() {
        const s = state.schedule;
        if (!s) return;

        $("#sched-task-name").textContent = s.nome_tarefa;
        $("#sched-time").value = s.hora_inicial || "08:00";
        updateSchedulePreview(s.hora_inicial || "08:00");

        const badge = $("#sched-status-badge");
        if (!s.suportado_nativo) {
            badge.className = "badge badge-warn";
            badge.textContent = `Manual (${s.sistema})`;
            $("#sched-platform-note").textContent =
                `Agendamento nativo é para Windows. No ${s.sistema}, adicione esta linha ao crontab:`;
            $("#sched-cmd-label").textContent = "Linha pronta para crontab (12h em 12h)";
            $("#sched-cmd-text").textContent = s.cron_exemplo;
            $("#btn-save-schedule").disabled = true;
            $("#btn-delete-schedule").disabled = true;
            $("#stat-schedule").textContent = "Cron";
            $("#stat-schedule-meta").textContent = `configurar no ${s.sistema}`;
        } else {
            $("#sched-platform-note").textContent = "Agendador de Tarefas do Windows (schtasks)";
            $("#sched-cmd-label").textContent = "Comando agendado";
            $("#sched-cmd-text").textContent = s.comando;
            $("#btn-save-schedule").disabled = false;
            $("#btn-delete-schedule").disabled = !s.ativo;
            if (s.ativo) {
                badge.className = "badge badge-ok";
                badge.textContent = "Ativo";
                $("#stat-schedule").textContent = s.horarios.join(" / ");
                $("#stat-schedule-meta").textContent = "agendado todo dia";
            } else {
                badge.className = "badge badge-muted";
                badge.textContent = "Desativado";
                $("#stat-schedule").textContent = "Inativo";
                $("#stat-schedule-meta").textContent = "clique em Agendamento 12h";
            }
        }

        $("#sched-next-run").textContent = s.proxima_execucao || "—";
        $("#sched-last-run").textContent = s.ultima_execucao || "—";
    }

    function appendLogLine(linha, nivel = "INFO") {
        const consoleEl = $("#log-console");
        const div = document.createElement("div");
        div.className = `log-line ${nivel}`;
        div.textContent = linha;
        consoleEl.appendChild(div);
        while (consoleEl.children.length > 500) {
            consoleEl.removeChild(consoleEl.firstChild);
        }
        if ($("#log-autoscroll").checked) {
            consoleEl.scrollTop = consoleEl.scrollHeight;
        }
    }

    async function loadState() {
        try {
            state.data = await api("/api/state");
            renderState();
        } catch (err) {
            showToast(`Erro ao carregar estado: ${err.message}`, "err");
        }
    }

    async function loadSchedule() {
        try {
            state.schedule = await api("/api/schedule");
            renderSchedule();
        } catch (err) {
            showToast(`Erro ao consultar agendamento: ${err.message}`, "err");
        }
    }

    async function loadLogs() {
        try {
            const res = await api("/api/logs");
            const consoleEl = $("#log-console");
            consoleEl.innerHTML = "";
            if (!res.logs || res.logs.length === 0) {
                appendLogLine("Nenhum log registrado ainda hoje.", "INFO");
            } else {
                res.logs.forEach((item) => appendLogLine(item.linha, item.nivel));
            }
        } catch (err) {
            showToast(`Erro ao carregar logs: ${err.message}`, "err");
        }
    }

    async function loadScreenshots() {
        try {
            const res = await api("/api/screenshots");
            const container = $("#screenshots-container");
            const shots = res.screenshots || [];
            if (shots.length === 0) {
                container.innerHTML = `<div class="empty-state" style="padding: 24px 12px;">
                    <p style="margin: 0;">Nenhuma screenshot de erro encontrada.</p>
                </div>`;
                return;
            }
            container.innerHTML = `<div class="screenshots-grid">${shots
                .map(
                    (s) => `
                <button class="shot-card" data-shot="${escapeHtml(s.nome)}">
                    <img src="/api/screenshots/${encodeURIComponent(s.nome)}" alt="${escapeHtml(s.nome)}" loading="lazy">
                    <div class="shot-meta">
                        <div class="shot-name">${escapeHtml(s.nome)}</div>
                        <div class="shot-date">${escapeHtml(s.modificado_em)} · ${s.tamanho_kb} KB</div>
                    </div>
                </button>`
                )
                .join("")}</div>`;

            $$(".shot-card").forEach((card) => {
                card.addEventListener("click", () => {
                    const nome = card.dataset.shot;
                    $("#lightbox-title").textContent = nome;
                    $("#lightbox-img").src = `/api/screenshots/${encodeURIComponent(nome)}`;
                    openModal("modal-lightbox");
                });
            });
        } catch (err) {
            showToast(`Erro ao listar screenshots: ${err.message}`, "err");
        }
    }

    function connectLogStream() {
        if (state.eventSource) state.eventSource.close();
        const es = new EventSource("/api/logs/stream");
        es.addEventListener("log", (evt) => {
            try {
                const item = JSON.parse(evt.data);
                appendLogLine(item.linha, item.nivel);
            } catch (_) {}
        });
        es.addEventListener("state", () => {
            loadState();
        });
        state.eventSource = es;
    }

    function bindEvents() {
        $$(".tab-btn").forEach((btn) => {
            btn.addEventListener("click", () => switchTab(btn.dataset.tab));
        });

        $$("[data-close-modal]").forEach((btn) => {
            btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
        });

        $$(".modal-backdrop").forEach((backdrop) => {
            backdrop.addEventListener("click", (e) => {
                if (e.target === backdrop) backdrop.classList.remove("open");
            });
        });

        $("#account-search").addEventListener("input", renderAccountsTable);

        $("#select-all-accounts").addEventListener("change", (e) => {
            const checked = e.target.checked;
            $$(".row-check").forEach((cb) => {
                cb.checked = checked;
                if (checked) state.selected.add(cb.dataset.user);
                else state.selected.delete(cb.dataset.user);
            });
            updateSelectedButton();
        });

        $("#btn-open-add").addEventListener("click", () => {
            $("#form-add-account").reset();
            $("#add-usar-padrao").checked = true;
            $("#add-senha-wrap").style.display = "none";
            openModal("modal-add-account");
            $("#add-usuario").focus();
        });

        $("#add-usar-padrao").addEventListener("change", (e) => {
            $("#add-senha-wrap").style.display = e.target.checked ? "none" : "flex";
        });

        $("#form-add-account").addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
                await api("/api/accounts", {
                    method: "POST",
                    body: JSON.stringify({
                        modo: "unica",
                        usuario: $("#add-usuario").value,
                        usar_senha_padrao: $("#add-usar-padrao").checked,
                        senha: $("#add-senha").value,
                    }),
                });
                closeModal("modal-add-account");
                showToast("Conta adicionada com sucesso.");
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#btn-open-batch").addEventListener("click", () => {
            $("#form-batch-account").reset();
            $("#batch-inicio").value = "1";
            $("#batch-fim").value = "5";
            $("#batch-usar-padrao").checked = true;
            $("#batch-senha-wrap").style.display = "none";
            openModal("modal-batch-account");
            $("#batch-prefixo").focus();
        });

        $("#batch-usar-padrao").addEventListener("change", (e) => {
            $("#batch-senha-wrap").style.display = e.target.checked ? "none" : "flex";
        });

        $("#form-batch-account").addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
                const res = await api("/api/accounts", {
                    method: "POST",
                    body: JSON.stringify({
                        modo: "lote",
                        prefixo: $("#batch-prefixo").value,
                        inicio: Number($("#batch-inicio").value),
                        fim: Number($("#batch-fim").value),
                        incluir_base: $("#batch-incluir-base").checked,
                        usar_senha_padrao: $("#batch-usar-padrao").checked,
                        senha: $("#batch-senha").value,
                    }),
                });
                closeModal("modal-batch-account");
                showToast(`${res.adicionadas.length} conta(s) adicionada(s).`);
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#edit-usar-padrao").addEventListener("change", (e) => {
            $("#edit-senha-wrap").style.display = e.target.checked ? "none" : "flex";
        });

        $("#form-edit-account").addEventListener("submit", async (e) => {
            e.preventDefault();
            const user = $("#edit-usuario").value;
            try {
                await api(`/api/accounts/${encodeURIComponent(user)}`, {
                    method: "PUT",
                    body: JSON.stringify({
                        usar_senha_padrao: $("#edit-usar-padrao").checked,
                        senha: $("#edit-senha").value,
                    }),
                });
                closeModal("modal-edit-account");
                showToast(`Conta ${user} atualizada.`);
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#btn-open-run").addEventListener("click", () => openRunModal(null));
        $("#btn-run-selected").addEventListener("click", () =>
            openRunModal(Array.from(state.selected))
        );

        $("#form-run").addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
                const res = await api("/api/run", {
                    method: "POST",
                    body: JSON.stringify({
                        modo: $("#run-modo").value,
                        headless: $("#run-headless").checked,
                        forcar: $("#run-forcar").checked,
                        contas: state.runTargetAccounts,
                    }),
                });
                closeModal("modal-run");
                showToast(`Execução iniciada para ${res.total_contas} conta(s).`);
                switchTab("logs");
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#sched-time").addEventListener("input", (e) => {
            updateSchedulePreview(e.target.value);
        });

        $("#btn-save-schedule").addEventListener("click", async () => {
            try {
                state.schedule = await api("/api/schedule", {
                    method: "POST",
                    body: JSON.stringify({ hora_inicial: $("#sched-time").value }),
                });
                renderSchedule();
                showToast(
                    `Agendamento ativado (${state.schedule.horarios.join(" e ")}).`
                );
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#btn-delete-schedule").addEventListener("click", async () => {
            if (!window.confirm("Desativar o agendamento automático de 12h em 12h?")) return;
            try {
                state.schedule = await api("/api/schedule", { method: "DELETE" });
                renderSchedule();
                showToast("Agendamento desativado.");
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#btn-copy-cmd").addEventListener("click", async () => {
            const text = $("#sched-cmd-text").textContent;
            try {
                await navigator.clipboard.writeText(text);
                showToast("Comando copiado.");
            } catch (_) {
                showToast("Selecione e copie o comando manualmente.", "err");
            }
        });

        $("#btn-clear-logs").addEventListener("click", () => {
            $("#log-console").innerHTML = "";
        });

        $("#btn-refresh-shots").addEventListener("click", loadScreenshots);

        $("#settings-form").addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
                const payload = {
                    url_base: $("#cfg-url-base").value,
                    navegador: $("#cfg-navegador").value,
                    paralelo: Number($("#cfg-paralelo").value),
                    max_tentativas: Number($("#cfg-tentativas").value),
                    timeout_ms: Number($("#cfg-timeout").value),
                    headless: $("#cfg-headless").checked,
                    otimizar_headless: $("#cfg-otimizar-headless").checked,
                    cooldown_votos_horas: Number($("#cfg-cooldown").value),
                    votos_esperados: Number($("#cfg-votos-esp").value),
                    timeout_confirmacao_voto_s: Number($("#cfg-timeout-voto").value),
                    espera_confirmacao_voto_s: Number($("#cfg-espera-voto").value),
                    intervalo_entre_contas_s: Number($("#cfg-intervalo-contas").value),
                    espera_rate_limit_s: Number($("#cfg-espera-rate-limit").value),
                    timezone: $("#cfg-timezone").value,
                    retencao_dias: Number($("#cfg-retencao").value),
                    notificar_apenas_erros: $("#cfg-notificar-erros").checked,
                };
                if (!$("#cfg-senha-padrao").disabled && $("#cfg-senha-padrao").value.trim()) {
                    payload.senha_padrao = $("#cfg-senha-padrao").value;
                }
                if (!$("#cfg-webhook").disabled) {
                    payload.webhook_discord = $("#cfg-webhook").value;
                }
                await api("/api/settings", {
                    method: "PUT",
                    body: JSON.stringify(payload),
                });
                showToast("Configurações salvas.");
                await loadState();
            } catch (err) {
                showToast(err.message, "err");
            }
        });

        $("#btn-shutdown").addEventListener("click", async () => {
            if (!window.confirm("Encerrar o painel local do AureumVoter?")) return;
            try {
                await api("/api/shutdown", { method: "POST" });
                document.body.innerHTML = `<div class="app-shell"><div class="panel"><div class="empty-state">
                    <h3>Painel encerrado</h3>
                    <p>Você já pode fechar esta aba. O agendamento de 12h em 12h continua funcionando normalmente.</p>
                </div></div></div>`;
            } catch (err) {
                showToast(err.message, "err");
            }
        });
    }

    async function init() {
        bindEvents();
        await Promise.all([loadState(), loadSchedule(), loadLogs()]);
        connectLogStream();
    }

    init();
})();
