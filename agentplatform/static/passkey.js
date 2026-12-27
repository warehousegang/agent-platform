// Makes a passkey from an invite link (/join) or signs in with one (/login). Every answer is checked on the server.
(() => {
  const button = document.querySelector("[data-passkey]"), note = document.querySelector("[data-passkey-note]");
  if (!button) return;
  const say = (text) => { note.textContent = text; };
  const bytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const text = (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  async function post(path, body) {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    const answer = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof answer.detail === "string" ? answer.detail : "Something went wrong. Try again.");
    return answer;
  }

  function sent(made, fields) {
    const response = {};
    for (const f of fields) if (made.response[f]) response[f] = text(made.response[f]);
    return { credential: { id: made.id, rawId: text(made.rawId), type: made.type, response } };
  }

  async function run(work) {
    button.disabled = true;
    say("");
    try {
      await work();
      location.assign("/");
    } catch (e) {
      say(e.name === "NotAllowedError" ? "That was cancelled or took too long. Try again."
        : e.name === "InvalidStateError" ? "This device already has that passkey. Sign in with it instead."
        : e.message);
      button.disabled = false;
    }
  }

  if (!window.PublicKeyCredential) {
    button.disabled = true;
    say("This browser doesn't support passkeys. Try a current version of Chrome, Safari, Edge or Firefox.");
    return;
  }

  if (button.dataset.passkey === "sign-in") {
    button.addEventListener("click", () => run(async () => {
      const { options: o } = await post("/passkeys/start");
      const made = await navigator.credentials.get({ publicKey: { ...o, challenge: bytes(o.challenge), allowCredentials: [] } });
      await post("/passkeys/sign-in", sent(made, ["clientDataJSON", "authenticatorData", "signature", "userHandle"]));
    }));
    return;
  }

  // The link's secret part is after the #, which browsers don't send. Take it out of the address bar too.
  const token = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  button.hidden = true;
  const who = document.querySelector("[data-who]");
  const open = () => post("/passkeys/join", { token });
  if (!token) { who.textContent = "Open the whole link you were sent. Part of it is missing."; return; }
  open().then((found) => {
    who.textContent = `This sets up sign-in to ${found.company} for ${found.email}.`;
    button.hidden = false;
  }, (e) => { who.textContent = e.message; });
  button.addEventListener("click", () => run(async () => {
    const { options: o } = await open();
    const made = await navigator.credentials.create({
      publicKey: { ...o, challenge: bytes(o.challenge), user: { ...o.user, id: bytes(o.user.id) }, excludeCredentials: [] },
    });
    await post("/passkeys/new", sent(made, ["clientDataJSON", "attestationObject"]));
  }));
})();
