/* Media fade-in. A picture that pops into place mid-scroll reads as a jolt;
   one that arrives with a short fade reads as loading, the way a phone's
   photo grid does. The fade is applied only once an image has actually
   decoded, so a cached image — which fires `load` before this script even
   runs, or is already complete when it does — never flashes from blank.

   `.is-loading` holds the element transparent until the picture is ready;
   a broken image drops the class too, so a 404 shows the alt text rather
   than an invisible hole. */
(function () {
  const SELECTOR = "img.thumb, img.avatar";

  function settle(img) {
    img.classList.remove("is-loading");
  }

  function watch(img) {
    if (img.complete && img.naturalWidth > 0) return; // already here
    img.classList.add("is-loading");
    img.addEventListener("load", () => settle(img), { once: true });
    img.addEventListener("error", () => settle(img), { once: true });
  }

  function scan(root) {
    root.querySelectorAll(SELECTOR).forEach(watch);
  }

  scan(document);

  /* The transcript and drawers add images after first paint (streamed beats,
     generated thumbs), so a node added later is picked up the same way. */
  new MutationObserver((records) => {
    for (const r of records) {
      for (const node of r.addedNodes) {
        if (!(node instanceof Element)) continue;
        if (node.matches(SELECTOR)) watch(node);
        scan(node);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();
