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
