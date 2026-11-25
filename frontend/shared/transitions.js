"use strict";

/* Add direction types without intercepting or replacing normal navigation. */
(() => {
  function routeName(url) {
    try {
      const path = new URL(url, window.location.href).pathname.replace(/\/+$/, "") || "/";
      if (path === "/ssh") return "to-ssh";
      if (path === "/") return "to-grab";
    } catch (_) { /* Unsupported or malformed activation data: use default fade. */ }
    return "";
  }

  function addDirection(event) {
    try {
      const transition = event.viewTransition;
      const activation = event.activation || (window.navigation && window.navigation.activation);
      if (!transition || !transition.types || typeof transition.types.add !== "function" || !activation) return;
      const destination = routeName(activation.entry && activation.entry.url);
      if (destination) transition.types.add(destination);
    } catch (_) { /* View Transitions are an optional enhancement. */ }
  }

  window.addEventListener("pageswap", addDirection);
  window.addEventListener("pagereveal", addDirection);
})();
