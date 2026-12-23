import { expect, test } from "@playwright/test";

// The composer is a controlled textarea whose value comes from the chat store.
// A React state update inside onChange commits before the store carries the
// new text, writes the old text back, and parks the caret at the end - so an
// edit in the middle of a draft lands every later character at the end.
// Only a browser reproduces this: jsdom does not re-run React's controlled
// value restore against a live caret.
test("typing in the middle of a draft keeps the caret there", async ({ page }) => {
  await page.goto("/");
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => window.localStorage.setItem("skein-user", "ava"));
  await page.goto("/chat");
  const composer = page.getByRole("textbox", { name: /Message/ });
  await composer.click();
  await page.keyboard.type("hello world");
  await page.keyboard.press("Home");
  await page.keyboard.type("AB");
  await composer.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(5, 5));
  await page.keyboard.type("CD");
  await expect(composer).toHaveValue("ABhelCDlo world");
  expect(await composer.evaluate((el: HTMLTextAreaElement) => el.selectionStart)).toBe(7);
});

// The rosters load after the composer mounts. One that arrives as a letter is
// typed commits the old draft and then the new one, and each write moves the
// caret. The two must meet inside a few milliseconds, so this tries many times.
test("a response that lands mid-word does not move the caret", async ({ page }) => {
  test.slow();
  await page.goto("/");
  await page.evaluate(() => window.localStorage.setItem("skein-user", "ava"));
  let held: (() => void)[] = [];
  await page.route(/\/api\/(chat\/(commands|specialists)|flocks|models|users)/, async (route) => {
    await new Promise<void>((release) => {
      held.push(release);
      setTimeout(release, 6000);
    });
    await route.continue().catch(() => {});
  });
  for (let load = 0; load < 10; load++) {
    held = [];
    await page.goto("/chat");
    const composer = page.getByRole("textbox", { name: /Message/ });
    await composer.click();
    await page.keyboard.type("hello world");
    await page.keyboard.press("Home");
    for (const letter of "ABCDEFGHIJKLMNOP") {
      held.shift()?.();
      await page.keyboard.type(letter);
    }
    await expect(composer).toHaveValue("ABCDEFGHIJKLMNOPhello world");
  }
});
