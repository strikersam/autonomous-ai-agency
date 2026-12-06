/**
 * Knowledge map (Graph tab default view).
 * Regression: the Graph tab drew only a company's graph, so repo docs, finished
 * tasks and ingested sources never appeared there.
 */
import { buildKnowledgeMapElements, GRAPH_SIZE } from '../v5/screens/KnowledgeMap';
import { buildGraphElements } from '../v5/screens/KnowledgeScreen';

const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '..', 'v5', 'screens', 'KnowledgeScreen.jsx'), 'utf-8');

const page = (slug, type) => ({ id: `page:${slug}`, label: slug, type, slug });
const data = (n = 3) => ({
  nodes: [
    { id: 'root', label: 'Knowledge base', type: 'root' },
    { id: 'agent:dev', label: 'dev', type: 'agent' },
    ...Array.from({ length: n }, (_, i) => page(`task-${i}`, 'task')),
    ...Array.from({ length: n }, (_, i) => page(`doc-${i}`, 'doc')),
  ],
  edges: [{ source: 'root', target: 'agent:dev' }, { source: 'agent:dev', target: 'page:task-0' }, { source: 'x', target: 'page:doc-0' }],
});

const inBounds = nodes => nodes.filter(n => n.type !== 'root').every(n => {
  const x = GRAPH_SIZE / 2 + n.radius * Math.cos(n.angle);
  const y = GRAPH_SIZE / 2 + n.radius * Math.sin(n.angle);
  return x >= 0 && x <= GRAPH_SIZE && y >= 0 && y <= GRAPH_SIZE;
});

test('every page becomes a node inside the canvas, hubs innermost', () => {
  const { nodes } = buildKnowledgeMapElements(data(60));
  expect(nodes.length).toBe(2 + 120);
  expect(inBounds(nodes)).toBe(true);
  const r = type => nodes.find(n => n.type === type).radius;
  expect(r('agent')).toBeLessThan(r('doc'));
  expect(r('doc')).toBeLessThan(r('task'));
});

test('edges to unknown nodes are dropped, known ones kept', () => {
  const { edges } = buildKnowledgeMapElements(data());
  expect(edges).toEqual([{ from: 'root', to: 'agent:dev' }, { from: 'agent:dev', to: 'page:task-0' }]);
});

test('an empty knowledge base yields no nodes', () => {
  expect(buildKnowledgeMapElements({ nodes: [{ id: 'root', type: 'root' }], edges: [] }).nodes).toEqual([]);
  expect(buildKnowledgeMapElements(null).nodes).toEqual([]);
});

test('company graph still lays out with the shared ring helper', () => {
  const { nodes } = buildGraphElements({ company: { name: 'A' }, systems: [{ id: 's' }], knowledge: [{ id: 'k' }] });
  expect(nodes.map(n => n.type)).toEqual(['company', 'system', 'knowledge']);
});

test('graph tab defaults to the knowledge map and map nodes open docs', () => {
  expect(src).toMatch(/React\.useState\('map'\)/);
  expect(src).toMatch(/<KnowledgeMapPanel onOpenDoc=\{setOpenDoc\}\/>/);
  expect(src).toMatch(/onOpen=\{setOpenDoc\}\/>\)\}/);
});
