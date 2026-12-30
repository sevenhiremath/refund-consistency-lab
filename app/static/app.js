// The pages work without this file. It only makes them quicker to use.
const find = (what, from = document) => from.querySelector(what);
const rupees = (n) => "₹" + n.toLocaleString("en-IN", { maximumFractionDigits: 2 });
let hiding;

function toast(text) {
  const box = find("#toast");
  box.textContent = text;
  box.hidden = false;
  clearTimeout(hiding);
  hiding = setTimeout(() => (box.hidden = true), 3200);
}

// Tabs only hide rows. Nothing is drawn again or fetched.
function show(kind) {
  const panel = find(".panel");
  panel.dataset.show = kind;
  let shown = 0;
  for (const row of panel.querySelectorAll(".row")) {
    row.hidden = kind !== "all" && row.dataset.kind !== kind;
    shown += !row.hidden;
  }
  for (const tab of panel.querySelectorAll(".tab")) tab.ariaPressed = tab.dataset.tab === kind;
  find(".none", panel).hidden = shown > 0;
}

// The send panel. A new ticket each time it opens means a new refund. Two clicks on the
// button carry the same ticket, so they are one refund.
const panel = find("#send");
const amount = find("#amt");
const left = () => Number(find("#order").selectedOptions[0].dataset.left);

function label() {
  const n = Number(amount.value.replaceAll(",", ""));
  find("#go").textContent = n > 0 ? "Send " + rupees(n) : "Send refund";
}
function pick() {
  amount.value = left();
  find("#left").textContent = `${rupees(left())} can be refunded. Send less for a part refund.`;
  find("#problem").hidden = true;
  label();
}
function open() {
  if (amount) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const text = btoa(String.fromCharCode(...bytes));
    find("[name=ticket]", panel).value =
      "rf_" + text.replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
    pick();
  }
  panel.showModal();
}
if (panel?.open) {
  panel.close();
  panel.showModal();
}
if (amount) {
  label();
  amount.addEventListener("input", label);
  find("#order").addEventListener("change", pick);
}

document.addEventListener("click", (event) => {
  const near = (what) => event.target.closest(what);
  const tab = near("[data-tab]");
  const copy = near("[data-copy]");
  if (tab) show(tab.dataset.tab);
  else if (near("[data-open]")) {
    event.preventDefault();
    open();
  } else if (near("[data-close]")) {
    event.preventDefault();
    panel.close();
  } else if (copy) {
    navigator.clipboard.writeText(copy.dataset.copy).then(
      () => toast("Link copied"),
      () => toast("Could not copy. Open the page and copy its address."),
    );
  }
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form === panel?.firstElementChild) {
    const n = Number(amount.value.replaceAll(",", ""));
    const problem = !(n > 0)
      ? "Enter an amount above zero."
      : n > left()
        ? `That is more than the ${rupees(left())} left on this order.`
        : "";
    if (problem) {
      event.preventDefault();
      find("#problem").textContent = problem;
      find("#problem").hidden = false;
      amount.focus();
      return;
    }
  }
  if (form.dataset.busy) event.preventDefault();
  form.dataset.busy = "yes";
});

// While a refund is on the way, look again now and then, and only swap what changed.
let wait = 2000;
let seen = find("main").innerHTML;
async function look(again = true) {
  const main = find("main");
  if (!document.hidden) {
    try {
      const answer = await fetch(location.pathname);
      const page = new DOMParser().parseFromString(await answer.text(), "text/html");
      const fresh = find("main", page);
      const kind = find(".panel")?.dataset.show;
      if (answer.ok && seen !== fresh.innerHTML) {
        seen = fresh.innerHTML;
        main.innerHTML = seen;
        document.title = page.title;
        if (kind) show(kind);
      }
      if (!("live" in fresh.dataset)) return;
    } catch {
      // Offline for a moment. The next look will tell.
    }
  }
  wait = Math.min(wait * 1.5, 30000);
  if (again) setTimeout(look, wait);
}
if (find("[data-live]")) setTimeout(look, wait);

const message = find("[data-toast]");
if (message) {
  history.replaceState(null, "", location.pathname);
  setTimeout(() => message.remove(), 3200);
}
addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  // Back was pressed. The page is shown at once, then brought up to date.
  for (const form of document.forms) delete form.dataset.busy;
  panel?.close();
  look(false);
});
