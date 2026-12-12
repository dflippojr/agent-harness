// Third pass (#1157): what changed since the #625 pass, chiefly the backend and model pickers that Fork from here and
// Run again gained in #664, plus the short-screen, 200% zoom and keyboard-only checks no spec held yet.
import { test, expect, openSession, expectDone, expectReflow, selfSizingTest, desktopTest } from './fixtures';
import type { Locator, Page } from '@playwright/test';

const settle = (page: Page) => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
const noOverflow = (page: Page) => expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

async function openForkSheet(page: Page) {
  await openSession(page, 'Tool rows');
  await expectDone(page);
  const checkpoint = page.locator('.note.checkpoint').first();
  await checkpoint.scrollIntoViewIfNeeded();
  const opener = checkpoint.getByRole('button', { name: 'Fork from here', exact: true });
  await opener.click();
  const sheet = page.getByRole('dialog', { name: 'Fork from checkpoint 1', exact: true });
  await expect(sheet).toBeVisible();
  return { sheet, opener, instruction: sheet.getByRole('textbox', { name: 'Instruction for the forked session', exact: true }) };
}

// A sheet scrolls inside itself when the viewport is short, so "reachable" means on screen once scrolled to.
async function expectReachable(button: Locator) {
  await button.scrollIntoViewIfNeeded();
  await expect(button).toBeInViewport({ ratio: 1 });
}

test('Fork from here asks for an instruction, offers backend and model, and the fork persists', async ({ signedIn: page }, info) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const { sheet, opener, instruction } = await openForkSheet(page);
  const backend = sheet.getByRole('combobox', { name: 'Backend', exact: true });
  const model = sheet.getByRole('combobox', { name: 'Model', exact: true });
  await expect(instruction).toBeFocused();
  // #664: the first choice keeps the session's own backend and model, which the server then picks.
  await expect(backend.locator('option')).toHaveText(['Same as this session (Local model)', 'Local model']);
  await expect(model).toBeDisabled();
  await expect(model).toHaveValue('');
  await sheet.getByRole('button', { name: 'Fork', exact: true }).click();
  await expect(sheet).toContainText('Enter an instruction.');
  await expect(sheet).toBeVisible();
  await backend.selectOption('local');
  await expect(model).toBeEnabled();
  await expect(model).toHaveValue('fake');
  await page.keyboard.press('Escape');
  await expect(sheet).toHaveCount(0);
  const sourceUrl = page.url();

  await opener.click();
  const prompt = `Fork instruction ${info.project.name}`;
  await instruction.fill(prompt);
  await backend.selectOption('local');
  await sheet.getByRole('button', { name: 'Fork', exact: true }).click();
  await expect(page).not.toHaveURL(sourceUrl);
  await expect(page).toHaveURL(/#\/s\/[^/]+$/);
  await expectDone(page);
  await expect(page.locator('header h1')).toHaveText('Fork: Tool rows');
  await expect(page.locator('main')).toContainText(prompt);
  await expect(page.locator('.session-strip-meta')).toHaveText('ui · local · fake');
  await page.reload();
  await expect(page.locator('.session-tabs')).toBeVisible();
  await expectDone(page);
  await expect(page.locator('main')).toContainText(prompt);
  expect(errors).toEqual([]);
});

test('Run again sheet: Escape starts nothing and returns focus; Local model starts a new session', async ({ signedIn: page }) => {
  await openSession(page, 'Failed run');
  const sourceUrl = page.url();
  const menuButton = page.getByRole('button', { name: 'Session menu', exact: true });
  const sheet = page.getByRole('dialog', { name: 'Run again as a new session?', exact: true });
  // The keyboard path, so focus has a defined opener in WebKit too (it does not focus a clicked button).
  await menuButton.focus();
  await page.keyboard.press('Enter');
  await page.getByRole('menuitem', { name: 'Run again as new session' }).focus();
  await page.keyboard.press('Enter');
  await expect(sheet).toBeVisible();
  await expect(sheet.getByRole('combobox', { name: 'Backend', exact: true }).locator('option'))
    .toHaveText(['Same as this session (Local model)', 'Local model']);
  await page.keyboard.press('Escape');
  await expect(sheet).toHaveCount(0);
  await expect(menuButton).toBeFocused();
  await expect(page).toHaveURL(sourceUrl);

  await menuButton.click();
  await page.getByRole('menuitem', { name: 'Run again as new session' }).click();
  await sheet.getByRole('combobox', { name: 'Backend', exact: true }).selectOption('local');
  await expect(sheet.getByRole('combobox', { name: 'Model', exact: true })).toHaveValue('fake');
  await sheet.getByRole('button', { name: 'Run again', exact: true }).click();
  await expect(page).not.toHaveURL(sourceUrl);
  await expect(page.locator('.session-strip .badge').first()).toHaveText('failed');
  await expect(page.locator('.session-strip-meta')).toHaveText('ui · local · fake');
});

selfSizingTest('Fork and Run again sheets reflow at 320/375/768/1440 and keep a draft through rotation, keyboard height and live resize', async ({ signedIn: page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const start = page.viewportSize()!;
  const { sheet, instruction } = await openForkSheet(page);
  await instruction.fill('Partly typed fork');
  const fork = sheet.getByRole('button', { name: 'Fork', exact: true });
  const check = async () => {
    await settle(page);
    await expect(sheet).toBeVisible();
    await expect(instruction).toHaveValue('Partly typed fork');
    await expect(instruction).toBeFocused();
    await noOverflow(page);
    await expectReachable(fork);
    await instruction.focus();
  };
  // Open sheet over the four reflow widths, then the live resize back to where it started.
  await expectReflow(page);
  await check();
  // Rotation and an on-screen keyboard's height (the contract's 60% approximation), from the phone's own size.
  const phone = { width: 375, height: 667 };
  for (const viewport of [phone, { width: phone.height, height: phone.width }, phone, { width: 375, height: 400 }, start]) {
    await page.setViewportSize(viewport);
    await check();
  }
  await sheet.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(sheet).toHaveCount(0);

  await page.getByRole('button', { name: 'Session menu', exact: true }).click();
  await page.getByRole('menuitem', { name: 'Run again as new session' }).click();
  const rerun = page.getByRole('dialog', { name: 'Run again as a new session?', exact: true });
  await expect(rerun).toBeVisible();
  await expectReflow(page);
  await expect(rerun).toBeVisible();
  await expectReachable(rerun.getByRole('button', { name: 'Run again', exact: true }));
  await rerun.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(rerun).toHaveCount(0);
  expect(errors).toEqual([]);
});

// Short screens and 200% browser zoom: at 1280x900 and 200% the page lays out in 640x450 CSS pixels.
desktopTest('Short screens and 200% zoom keep pages unclipped and the approval and Fork buttons reachable', async ({ signedIn: page }) => {
  for (const viewport of [{ width: 1280, height: 600 }, { width: 1024, height: 500 }, { width: 640, height: 450 }]) {
    await test.step(`${viewport.width}x${viewport.height}`, async () => {
      await page.setViewportSize(viewport);
      await settle(page);
      for (const route of ['#/chat', '#/agents', '#/new', '#/jobs', '#/jobs/new', '#/settings']) {
        await page.goto('/' + route);
        await expect(page.locator('#conn')).toHaveAttribute('data-state', 'live');
        await expect(page.locator('main')).not.toContainText('Loading…');
        await noOverflow(page);
      }
      await openSession(page, 'Tab bar tour');
      await expect(page.getByPlaceholder('Continue this session…')).toBeInViewport({ ratio: 1 });
      await openSession(page, 'Protected settings');
      const approval = page.getByRole('region', { name: 'Approval needed', exact: true });
      await expect(approval).toBeVisible();
      await expectReachable(approval.getByRole('button', { name: '✓ Approve', exact: true }));
      await expectReachable(approval.getByRole('button', { name: '✕ Deny', exact: true }));
      const { sheet } = await openForkSheet(page);
      await expectReachable(sheet.getByRole('button', { name: 'Fork', exact: true }));
      await noOverflow(page);
      await page.keyboard.press('Escape');
      await expect(sheet).toHaveCount(0);
    });
  }
});

desktopTest('Keyboard only: every Tab stop on Agents shows a focus ring on screen; theme and Session menu work from the keyboard', async ({ signedIn: page }) => {
  await page.goto('/#/agents');
  await expect(page.locator('#split-list a.agent-row').first()).toBeVisible();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  const stops: string[] = [];
  for (let i = 0; i < 60; i++) {
    await page.keyboard.press('Tab');
    const stop = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      if (!el || el === document.body) return null;
      const style = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      const ring = (style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0) || style.boxShadow !== 'none';
      const onScreen = r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
      const name = (el.getAttribute('aria-label') || el.querySelector('h2, h3')?.textContent || el.textContent || el.getAttribute('placeholder') || '')
        .trim().replace(/\s+/g, ' ');
      return { name, ring, onScreen };
    });
    if (!stop) break;
    expect(stop, `Tab stop ${i}`).toMatchObject({ ring: true, onScreen: true });
    stops.push(stop.name);
  }
  // The rail first, then search, then the rows, and Settings last.
  expect(stops.slice(0, 8)).toEqual(['Stables home', 'Chat', expect.stringMatching(/^Agents/), 'Jobs', 'Images', expect.stringMatching(/Profile$/),
    expect.stringMatching(/New task$/), 'Search']);
  for (const title of ['Protected settings', 'Failed run', 'Tool rows', 'Tab bar tour']) expect(stops).toContain(title);
  expect(stops.at(-1)).toBe('Settings');

  await page.goto('/#/profile/appearance');
  await page.locator('button.theme-choice', { hasText: 'Dark' }).focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.locator('button.theme-choice', { hasText: 'System' }).focus();
  await page.keyboard.press(' ');
  await expect(page.locator('html')).not.toHaveAttribute('data-theme', /./);

  await openSession(page, 'Tab bar tour');
  const menuButton = page.getByRole('button', { name: 'Session menu', exact: true });
  await menuButton.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('menuitem', { name: 'Rename' })).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(page.getByRole('menuitem', { name: 'Run again as new session' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('menu', { name: 'Session' })).toBeHidden();
  await expect(menuButton).toBeFocused();
});
