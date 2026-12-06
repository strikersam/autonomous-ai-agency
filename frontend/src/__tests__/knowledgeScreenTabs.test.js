/**
 * knowledgeScreenTabs.test.js
 *
 * Regressions that made the Knowledge base look empty and inert:
 *  - the "New doc" modal was rendered inside the Sources tab, so the Docs
 *    tab's "New doc" button did nothing visible;
 *  - doc cards had no click handler, so a doc could never be read;
 *  - activity rows ignored `category` (what log_activity stores), so every row
 *    read "System" and the Human/Note filters were always empty;
 *  - the search box filtered only docs.
 *
 * Source-inspection test, matching knowledgeGraphTab.test.js.
 */

const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(
  path.join(__dirname, '..', 'v5', 'screens', 'KnowledgeScreen.jsx'),
  'utf-8'
);

function tabBlock(name) {
  const start = src.indexOf(`{tab === '${name}' && (`);
  const next = src.indexOf('{tab === ', start + 1);
  return src.slice(start, next);
}

describe('Knowledge screen tabs', () => {
  test('the New doc modal is not nested in the Sources tab', () => {
    expect(tabBlock('sources')).not.toMatch(/showNewDoc &&/);
    expect(src.indexOf('{showNewDoc && (')).toBeGreaterThan(src.indexOf("{tab === 'graph' &&"));
  });

  test('doc cards open a viewer that loads the page', () => {
    expect(src).toMatch(/<DocCard key=\{doc\.id\} doc=\{doc\} onOpen=\{setOpenDoc\}\/>/);
    expect(src).toMatch(/onClick=\{\(\) => onOpen && onOpen\(doc\)\}/);
    expect(src).toMatch(/api\.getWikiPage\(slug\)/);
  });

  test('activity rows read the stored category and classify human/note/agent', () => {
    expect(src).toMatch(/log\.event_type \|\| log\.type \|\| log\.category/);
    expect(src).toMatch(/et === 'quick_note' \? 'note' : \(log\.user_id \? 'human' : 'agent'\)/);
  });

  test('search filters activity and sources, not only docs', () => {
    expect(src).toMatch(/filteredActivity = activity\.filter\([^\n]*matches\(/);
    expect(src).toMatch(/filteredSources\.map\(s => <SourceRow/);
  });
});
