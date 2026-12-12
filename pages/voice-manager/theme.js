// The host may update data-theme on every context message. Keep manual overrides.
const node = document.getElementById("appearance");
const root = document.documentElement;
const bridge = window.AstrBotPluginPage;
const system = matchMedia("(prefers-color-scheme: dark)");
const initial =
  new URLSearchParams(location.search).get("theme") || root.dataset.theme;
const modes = {
  auto: [
    "自动",
    '<rect x="2.5" y="4" width="19" height="13" rx="2"/><path d="M12 17v3m-4 0h8"/>',
  ],
  light: [
    "浅色",
    '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
  ],
  dark: [
    "深色",
    '<path d="M20.8 14.2A9.3 9.3 0 0 1 9.8 3.1a9.3 9.3 0 1 0 11 11.1Z"/>',
  ],
};
const icon = (key) =>
  '<svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.7">' +
  modes[key][1] +
  "</svg>";
let mode = node.dataset.initial || "auto";
let host = initial === "dark" || initial === "light" ? initial : null;
let changed = false;
node.innerHTML =
  '<button type="button" id="choose-mode" aria-controls="mode-menu" aria-expanded="false"></button><div id="mode-menu" role="group" aria-label="页面外观" hidden>' +
  Object.entries(modes)
    .map(
      ([key, [label]]) =>
        '<button type="button" data-mode="' +
        key +
        '">' +
        icon(key) +
        label +
        '<svg width="16" height="16" viewBox="0 0 20 20" aria-hidden="true"><path d="m4 10 4 4 8-8" fill="none" stroke="currentColor" stroke-width="2"/></svg></button>',
    )
    .join("") +
  '</div><div role="status" hidden></div>';
const toggle = node.querySelector("#choose-mode"),
  menu = node.querySelector("#mode-menu"),
  notice = node.querySelector("[role=status]");
function apply() {
  root.dataset.theme =
    mode === "auto" ? host || (system.matches ? "dark" : "light") : mode;
  root.dataset.appearance = mode;
  if (toggle.dataset.icon !== mode) {
    toggle.dataset.icon = mode;
    toggle.innerHTML = icon(mode);
  }
  toggle.title =
    "页面外观 · " +
    modes[mode][0] +
    (mode === "auto" ? (host ? "（跟随 AstrBot）" : "（跟随系统）") : "");
  toggle.setAttribute("aria-label", toggle.title);
  for (const item of menu.children)
    item.setAttribute("aria-pressed", String(item.dataset.mode === mode));
}
function close() {
  menu.hidden = true;
  toggle.setAttribute("aria-expanded", "false");
}
apply();
system.addEventListener("change", apply);
bridge?.onContext?.((context) => {
  if (typeof context.isDark === "boolean")
    host = context.isDark ? "dark" : "light";
  apply();
});
toggle.onclick = () => {
  if (!menu.hidden) {
    close();
    return;
  }
  const pos = toggle.getBoundingClientRect();
  menu.hidden = false;
  menu.style.left =
    Math.max(
      8,
      Math.min(pos.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8),
    ) + "px";
  menu.style.top =
    Math.max(4, Math.min(pos.bottom + 7, innerHeight - menu.offsetHeight - 8)) +
    "px";
  toggle.setAttribute("aria-expanded", "true");
  menu.querySelector("[aria-pressed=true]").focus({ preventScroll: true });
};
document.addEventListener("pointerdown", (e) => {
  if (!node.contains(e.target)) close();
});
node.addEventListener("focusout", (e) => {
  if (!node.contains(e.relatedTarget)) close();
});
window.addEventListener("resize", close);
document.addEventListener(
  "scroll",
  () => {
    if (menu.hidden) return;
    const pos = toggle.getBoundingClientRect();
    if (pos.bottom < 0 || pos.top > innerHeight) close();
    else
      menu.style.top =
        Math.max(
          4,
          Math.min(pos.bottom + 7, innerHeight - menu.offsetHeight - 8),
        ) + "px";
  },
  true,
);
node.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    close();
    toggle.focus({ preventScroll: true });
  }
  if (!menu.hidden && ["ArrowUp", "ArrowDown"].includes(e.key)) {
    e.preventDefault();
    const index = [...menu.children].indexOf(document.activeElement);
    menu.children[(index + (e.key === "ArrowDown" ? 1 : 2)) % 3].focus({
      preventScroll: true,
    });
  }
});
menu.onclick = async (e) => {
  const option = e.target.closest("[data-mode]");
  if (!option || toggle.disabled) return;
  close();
  changed = true;
  notice.hidden = true;
  mode = option.dataset.mode;
  const { left, top } = toggle.getBoundingClientRect();
  if (
    document.startViewTransition &&
    !matchMedia("(prefers-reduced-motion: reduce)").matches
  ) {
    root.style.setProperty(
      "--mode-origin",
      left + 18 + "px " + (top + 18) + "px",
    );
    document.startViewTransition(apply);
  } else apply();
  toggle.disabled = true;
  try {
    const result = await bridge.apiPost("page/appearance", { mode });
    if (result.mode !== mode) throw Error();
  } catch {
    notice.textContent = "外观未保存，仅本次生效。";
    notice.hidden = false;
    setTimeout(() => (notice.hidden = true), 4300);
  } finally {
    toggle.disabled = false;
    toggle.focus({ preventScroll: true });
  }
};
if (bridge)
  bridge
    .ready()
    .then(() => bridge.apiGet("page/appearance"))
    .then((result) => {
      if (!changed && Object.hasOwn(modes, result?.mode)) {
        mode = result.mode;
        apply();
      }
    })
    .catch(() => {
      /* Keep the in-page switch usable when settings are offline. */
    });
