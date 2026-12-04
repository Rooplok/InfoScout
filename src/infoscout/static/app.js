const sourceKind = document.getElementById("source-kind");
const sourceAddress = document.getElementById("source-address");
if (sourceKind && sourceAddress) {
  const placeholders = {
    rss: "https://example.org/feed.xml",
    github: "owner/repository или https://github.com/owner/repository",
  };
  sourceKind.addEventListener("change", () => {
    sourceAddress.placeholder = placeholders[sourceKind.value];
  });
}

const feedFilters = document.getElementById("feed-filter");
if (feedFilters) {
  feedFilters.elements.namedItem("project").addEventListener("change", () => feedFilters.requestSubmit());
}

for (const form of document.querySelectorAll(".project-tracking")) {
  form.elements.namedItem("tracked").addEventListener("change", () => form.requestSubmit());
}

const modelTest = document.getElementById("model-test");
if (modelTest) {
  const button = modelTest.querySelector("button");
  const status = document.getElementById("model-test-status");
  const previousStatus = status.textContent;
  const previousClass = status.className;
  modelTest.addEventListener("submit", () => {
    button.disabled = true;
    status.classList.remove("passed", "failed");
    status.textContent = "Проверка выполняется…";
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && button.disabled) {
      button.disabled = false;
      status.textContent = previousStatus;
      status.className = previousClass;
    }
  });
}

const wasBusy = document.body.dataset.busy === "true";
if (wasBusy) {
  const timer = setInterval(async () => {
    try {
      const response = await fetch("/status", { cache: "no-store" });
      if (!response.ok) return;
      const state = await response.json();
      if (!state.busy && !document.activeElement?.matches("input, textarea, select")) {
        clearInterval(timer);
        window.location.reload();
      }
    } catch {
      // The next poll can recover when the local server is reachable.
    }
  }, 3000);
}
