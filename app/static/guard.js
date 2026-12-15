/* Name-typing guard for destructive forms.

   Every guarded form already submits on its own, so a browser with JS off gets a live button
   and the server's own name check still applies — the script is an extra step, not the only
   one. Here the button starts disabled and only unlocks once the typed value matches the
   `data-name` on the input. The templates pair this with a confirm() dialog on submit and
   main.py re-checks the name again after the POST, so a world cannot go by a stray click.

   Both sides compare trimmed and case-insensitively: the point is deliberate effort, not the
   exact reproduction of someone's punctuation, and a name typed in a different case is still
   obviously the same name. */
for (const form of document.querySelectorAll(".danger-zone form")) {
  const input = form.querySelector('input[name="confirm"]');
  const button = form.querySelector("button");
  if (!input || !button) continue;

  const want = (input.dataset.name || "").trim().toLowerCase();
  const sync = () => {
    button.disabled = input.value.trim().toLowerCase() !== want;
  };

  input.addEventListener("input", sync);
  sync();
}
