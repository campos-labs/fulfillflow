document.addEventListener("submit", (event) => {
    if (!event.target.matches('form[data-occurrence-action="close"]')) return;
    const note = document.querySelector('form[data-occurrence-action="notes"] textarea');
    if (!note?.value.trim()) return;

    const discard = window.confirm(
        "Há uma providência não salva. Descartar esse texto e encerrar a ocorrência?"
    );
    if (!discard) {
        event.preventDefault();
        note.focus();
    }
});

// The panel survives swaps. Keep its deadline and timer independent of the case forms.
(() => {
    const panel = document.getElementById("occurrence-logistics");
    if (!panel) return;
    const button = panel.querySelector("#refresh-logistics");
    const message = panel.querySelector("[data-observation-message]");
    const actions = document.querySelectorAll("form[data-occurrence-action]");
    function allowActions(allowed) {
        for (const form of actions) form.querySelector("button[type=submit]").disabled = !allowed;
    }
    let timer;
    let deadline;
    function expired() {
        if (performance.now() < deadline) return false;
        message.textContent = "Prazo de consulta encerrado. Use Atualizar para consultar novamente.";
        return true;
    }
    panel.addEventListener("htmx:beforeRequest", (event) => {
        clearTimeout(timer);
        if (event.detail.requestConfig.triggeringEvent?.type !== "observe") {
            deadline = performance.now() + 30000;
        }
        button.disabled = true;
    });
    panel.addEventListener("htmx:beforeSwap", (event) => {
        if (!panel.isConnected || expired()) event.detail.shouldSwap = false;
    });
    panel.addEventListener("htmx:afterRequest", (event) => {
        const status = event.detail.xhr.status;
        button.disabled = false;
        if (status === 401 || status === 403) {
            allowActions(false);
            message.textContent = status === 401 ? "Sessão expirada. Entre novamente em outra aba e use Atualizar para consultar." : "Acesso negado.";
            return;
        }
        if (!panel.isConnected || expired()) return;
        const pending = panel.querySelector('[data-pending="yes"]');
        if (status !== 200) {
            message.textContent = "Consulta indisponível. Use Atualizar para tentar novamente.";
            return;
        }
        // A login in another tab can replace the session while this draft stays open.
        const current = panel.querySelector("#logistics-result [data-actor]");
        if (!current?.dataset.csrf || current.dataset.actor !== panel.dataset.actor) {
            allowActions(false);
            message.textContent = "Usuário diferente. Volte à conta original e use Atualizar para retomar o atendimento.";
            return;
        }
        const token = current.dataset.csrf;
        for (const form of actions) form.elements.csrf_token.value = token;
        const logout = document.querySelector('form[action="/auth/logout"] [name="csrf_token"]');
        if (logout) logout.value = token;
        document.body.setAttribute("hx-headers", JSON.stringify({"X-CSRF-Token": token}));
        allowActions(true);
        message.textContent = pending ? "Acompanhando notificações por até 30 segundos." : "";
        if (pending) {
            timer = setTimeout(() => {
                if (panel.isConnected && !expired()) htmx.trigger(panel, "observe");
            }, 1500);
        }
    });
    window.addEventListener("pagehide", () => clearTimeout(timer));
})();
