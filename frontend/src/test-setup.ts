import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";

// jsdom 31 implements pointer capture, and setPointerCapture throws for a pointer that
// isn't pressed: fireEvent's synthetic pointers never are. The tests were written for
// jsdom without it (the components call it as `?.`, so it's skipped), so take it away.
const capture: Partial<Element> = Element.prototype;
delete capture.setPointerCapture;
delete capture.releasePointerCapture;
delete capture.hasPointerCapture;

afterEach(() => {
  cleanup();
  localStorage.clear();
  sessionStorage.clear();
  document.documentElement.className = "";
  document.documentElement.removeAttribute("style");
  vi.unstubAllGlobals();
});
