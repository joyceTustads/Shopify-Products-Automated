// Small helpers. Inline scripts are blocked by the Content-Security-Policy, so behaviour lives here.
document.addEventListener("submit", (event) => {
  const form = event.target;
  const question = form.getAttribute("data-confirm");
  if (question && !window.confirm(question)) {
    event.preventDefault();
  }
});
