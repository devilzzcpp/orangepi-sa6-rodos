const refreshDelay = 2000;
const refreshUrl = new URL(window.location.href);
refreshUrl.searchParams.delete("error");

async function refreshDashboard() {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 4000);

  try {
    const response = await fetch(refreshUrl, { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error("Страница недоступна");

    const next = new DOMParser().parseFromString(await response.text(), "text/html");
    const nextToken = next.querySelector("#commands input[name=token]");
    if (!nextToken) throw new Error("Нет данных приложения");

    for (const section of document.querySelectorAll("[data-live]")) {
      // Пока читают старые записи, оставляем прокрученный журнал на месте.
      if (section.id === "journal" && section.scrollTop > 0) continue;
      const updated = next.getElementById(section.id);
      if (updated && updated.innerHTML !== section.innerHTML) {
        section.replaceChildren(...updated.childNodes);
      }
    }

    document.querySelector("#commands input[name=token]").value = nextToken.value;
    const buttons = new Map(
      Array.from(next.querySelectorAll('button[form="commands"]'), button => [button.value, button.disabled])
    );
    for (const button of document.querySelectorAll('button[form="commands"]')) {
      if (buttons.has(button.value)) button.disabled = buttons.get(button.value);
    }
  } catch {
    const connection = document.getElementById("pi-connection");
    connection.classList.replace("ok", "bad");
    connection.textContent = "Orange Pi · нет связи · показаны старые данные";
  } finally {
    window.clearTimeout(timeout);
    window.setTimeout(refreshDashboard, refreshDelay);
  }
}

window.setTimeout(refreshDashboard, refreshDelay);
