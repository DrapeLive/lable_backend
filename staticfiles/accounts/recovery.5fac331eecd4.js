(() => {
  const fragment = window.location.hash.slice(1);
  if (fragment) window.history.replaceState(null, "", window.location.pathname);
  const form = document.getElementById("credential-form");
  if (!form) return;
  const field = document.getElementById("recovery-code");
  const code = fragment || field.value;
  if (!/^[A-Za-z0-9_-]{24,128}$/.test(code)) {
    document.getElementById("missing-code").hidden = false;
    return;
  }
  field.value = code;
  form.hidden = false;
  const showPassword = document.getElementById("show-password");
  showPassword?.addEventListener("change", () => {
    for (const field of form.querySelectorAll('input[autocomplete$="password"]')) {
      field.type = showPassword.checked ? "text" : "password";
    }
  });
  form.addEventListener("submit", (event) => {
    const button = form.querySelector('button[type="submit"]');
    if (button.disabled) {
      event.preventDefault();
      return;
    }
    button.disabled = true;
    button.textContent = "Submitting…";
  });
})();
