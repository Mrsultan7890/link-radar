(() => {
  const storageKey = "gather.nativeAdPosition";

  function choose(cardCount) {
    if (cardCount < 6) return null;

    const positions = Array.from(
      { length: Math.min(8, cardCount - 1) - 3 },
      (_, index) => index + 4,
    );
    if (!positions.length) return null;

    let previous = null;
    try {
      const stored = Number(sessionStorage.getItem(storageKey));
      if (Number.isInteger(stored)) previous = stored;
    } catch (error) {
      console.warn("Could not read the native ad position for this session.", error);
    }

    const choices = positions.length > 1
      ? positions.filter((position) => position !== previous)
      : positions;
    const position = choices[Math.floor(Math.random() * choices.length)];

    try {
      sessionStorage.setItem(storageKey, String(position));
    } catch (error) {
      console.warn("Could not save the native ad position for this session.", error);
    }
    return position;
  }

  function repositionServerAd() {
    const grid = document.querySelector(".listing-grid");
    const slot = grid?.querySelector(".native-ad-slot");
    if (!grid || !slot) return;

    const cards = grid.querySelectorAll(".listing-card");
    const position = choose(cards.length);
    if (position !== null) cards[position - 1].after(slot);
  }

  window.gatherNativeAdPlacement = { choose };
  document.addEventListener("DOMContentLoaded", repositionServerAd, { once: true });
})();
