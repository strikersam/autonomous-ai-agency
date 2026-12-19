/**
 * mobileShellLayout.test.js
 *
 * Pins the phone layout contract of the v5 app shell (src/index.css). Vitest
 * runs with css:false and JSDOM has no layout engine, so this inspects the
 * stylesheet itself (same source-inspection convention as the other
 * *.test.js files here). The behaviour behind each assertion was checked in a
 * browser at 375x812; see CHANGELOG.md.
 *
 * Regressions it guards:
 *  1. Home could not be scrolled far enough on a phone: "System details" stayed
 *     half under the fixed bottom bar, because .shell-main's padding-bottom
 *     (the bar clearance) was laid out after the height:100% .v5-screen
 *     wrapper, not after the content that overflowed it.
 *  2. In the menu drawer, after scrolling the menu, taps landed on the item
 *     below the one under the finger: the drawer's entrance animations used
 *     fill-mode `both`, which kept a transform layer on the drawer while open.
 */

const fs = require('fs');
const path = require('path');

const css = fs.readFileSync(path.join(__dirname, '..', 'index.css'), 'utf-8');

// Body of the first top-level rule whose selector is exactly `selector`.
function ruleBody(selector) {
  const esc = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = css.match(new RegExp(`(^|\\n)${esc}\\s*\\{([^}]*)\\}`));
  if (!m) throw new Error(`rule not found: ${selector}`);
  return m[2];
}

describe('v5 shell: phone layout contract', () => {
  test('the main area is the scroll container', () => {
    expect(ruleBody('.shell')).toMatch(/height:\s*100dvh/);
    expect(ruleBody('.shell-main')).toMatch(/overflow-y:\s*auto/);
  });

  test('the bottom bar is in flow, so the scroll area ends where it begins', () => {
    const nav = ruleBody('.shell-bottomnav');
    expect(nav).not.toMatch(/position:\s*fixed/);
    expect(nav).toMatch(/flex-shrink:\s*0/);
    // No clearance padding is needed (or works) once the bar is in flow.
    expect(ruleBody('.shell-main')).not.toMatch(/padding-bottom/);
  });

  test('the bottom bar and menu button stay hidden on desktop', () => {
    const desktop = css.slice(css.indexOf('@media (min-width: 1024px) {\n  .shell-sidebar'));
    expect(desktop).toMatch(/^@media \(min-width: 1024px\) \{\n  \.shell-sidebar \{ display: block; \}\n  \.shell-menu-btn, \.shell-bottomnav \{ display: none; \}/);
  });

  test('drawer animations do not leave a filled transform behind', () => {
    for (const sel of ['.shell-drawer', '.shell-drawer-panel']) {
      const anim = (ruleBody(sel).match(/animation:([^;]*);/) || [])[1] || '';
      expect(anim).not.toMatch(/\b(both|forwards)\b/);
    }
    // The backdrop fades with opacity only (fadeIn also translates).
    expect(ruleBody('.shell-drawer')).not.toMatch(/fadeIn/);
  });

  test('the drawer menu scroller fits the panel and contains its overscroll', () => {
    expect(ruleBody('.shell-drawer-panel')).toMatch(/flex-direction:\s*column/);
    const inner = ruleBody('.shell-drawer-panel .shell-sidebar-inner');
    expect(inner).toMatch(/min-height:\s*0/);
    expect(inner).toMatch(/overscroll-behavior:\s*contain/);
  });

  test('no CSS zoom anywhere (Chrome hit-tests zoomed scrollers wrongly)', () => {
    expect(css).not.toMatch(/(^|[\s;{])zoom\s*:/);
  });
});
