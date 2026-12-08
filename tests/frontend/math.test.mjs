import test from 'node:test';
import assert from 'node:assert/strict';
import {Marked} from '../../web/vendor/marked/marked.esm.js';
import {buildMath, inlineMath, mathExtension, mathTree, renderMath, writtenByModel} from '../../web/math.js';

const html = (mode, text) => new Marked({gfm: true, async: false}).use(mathExtension(mode)).parse(text);
const formulas = (mode, text) => [...html(mode, text).matchAll(/<code class="math-tex( math-display)?">([^<]*)<\/code>/g)]
  .map(([, display, tex]) => (display ? 'display:' : 'inline:') + tex.replaceAll('&amp;', '&').replaceAll('&lt;', '<'));

// A document that records what was built, enough for the builder under test.
function fakeDocument() {
  const element = (name, namespace) => ({name, namespace, attributes: {}, style: {}, children: [],
    setAttribute(key, value) { this.attributes[key] = value; }, append(...nodes) { this.children.push(...nodes.flatMap(node => node.fragment ? node.children : [node])); }});
  return {createElementNS: (namespace, name) => element(name, namespace), createElement: name => element(name, 'html'),
    createTextNode: text => ({text}), createDocumentFragment: () => ({fragment: true, children: [], append(...nodes) { this.children.push(...nodes); }})};
}
const names = node => node.text !== undefined ? [] : [node.name, ...node.children.flatMap(names)];
const text = node => node.text !== undefined ? node.text : node.children.map(text).join('');
const build = (tex, display = false) => buildMath(mathTree(tex, display), fakeDocument());

test('dollar formulas are found and prices are left alone', () => {
  assert.deepEqual(formulas('dollar', 'El espacio $\\mathbb{R}^3$ y la norma $\\|x\\|_2$.'), ['inline:\\mathbb{R}^3', 'inline:\\|x\\|_2']);
  for (const prose of ['Cuesta $5 y $10 al mes.', 'Entre $5-$10.', 'Paga US$5 o US$7$.', 'Usa $HOME y $PATH aquí.', 'Queda $ 5 $ suelto.', 'Un \\$5 escapado y otro \\$6.'])
    assert.deepEqual(formulas('dollar', prose), [], prose);
  assert.match(html('dollar', 'Un \\$5 escapado.'), /Un \$5 escapado\./);
  assert.deepEqual(formulas('dollar', 'Vale $3 y además $x_1 + x_2$ suma.'), ['inline:x_1 + x_2']);
  const mixed = 'El precio sigue siendo $5 o $10 al mes; en código `$x$` y `\\(y\\)` no cambian.';
  assert.deepEqual(formulas('tex', mixed), []);
  assert.match(html('tex', mixed), /\$5 o \$10 al mes; en código <code>\$x\$<\/code> y <code>\\\(y\\\)<\/code> no cambian\./);
});

test('display formulas are read alone on their lines or inside a sentence', () => {
  assert.deepEqual(formulas('dollar', 'Antes.\n\n$$\n\\int_0^1 x\\,dx = \\tfrac12\n$$\n\nDespués.'), ['display:\\int_0^1 x\\,dx = \\tfrac12']);
  assert.match(html('dollar', 'Antes.\n$$a^2+b^2=c^2$$\nDespués.'), /<p>Antes\.<\/p>\n<p><code class="math-tex math-display">a\^2\+b\^2=c\^2<\/code><\/p>\n<p>Después\.<\/p>/);
  assert.deepEqual(formulas('dollar', 'Por tanto $$E=mc^2$$ siempre.'), ['display:E=mc^2']);
  // A blank line ends a paragraph in TeX too: an opening without its closing is not a formula.
  assert.deepEqual(formulas('dollar', '$$\nx = 1\n\nTexto normal con $$ suelto.'), []);
});

test('backslash delimiters are formulas only in text written by a model', () => {
  const answer = 'Sea \\(f(x) = x^2\\). Entonces\n\\[\n\\begin{aligned} a &= b \\\\ c &= d \\end{aligned}\n\\]\ny \\(x \\in [0, 1]\\).';
  assert.deepEqual(formulas('tex', answer), ['inline:f(x) = x^2', 'display:\\begin{aligned} a &= b \\\\ c &= d \\end{aligned}', 'inline:x \\in [0, 1]']);
  // The application escapes brackets this way in the answers it composes: they must stay brackets.
  const composed = '| manual \\(v2\\)\\.pdf \\[1\\] | Intel Core \\(12th gen\\) |';
  assert.deepEqual(formulas('dollar', composed), []);
  assert.match(html('dollar', composed), /manual \(v2\)\.pdf \[1\] \| Intel Core \(12th gen\)/);
  assert.deepEqual(formulas('tex', 'Sin cierre \\(x + y y nada más.'), []);
});

test('code, links and emphasis keep their meaning around formulas', () => {
  assert.deepEqual(formulas('tex', 'En código `$x$` y `\\(y\\)` no.\n\n```\n$$\nz\n$$\n```\n'), []);
  assert.match(html('tex', 'En código `$x$` no.'), /<code>\$x\$<\/code>/);
  const mixed = html('tex', '**Nota:** $a_i$ y $b_j$ con [enlace](https://example.org/a_b) y $x<y$.');
  assert.deepEqual(formulas('tex', '**Nota:** $a_i$ y $b_j$ con [enlace](https://example.org/a_b) y $x<y$.'), ['inline:a_i', 'inline:b_j', 'inline:x<y']);
  assert.match(mixed, /<strong>Nota:<\/strong>/);
  assert.match(mixed, /href="https:\/\/example\.org\/a_b"/);
  assert.doesNotMatch(mixed, /<em>/);
  assert.match(html('dollar', '# Título con $n$'), /<h1>Título con <code class="math-tex">n<\/code><\/h1>/);
});

test('the scanner honours TeX escapes inside a formula', () => {
  assert.deepEqual(inlineMath('$a\\$b$ resto', ' '), {raw: '$a\\$b$', text: 'a\\$b', display: false});
  assert.deepEqual(inlineMath('\\[ a \\\\] b \\] resto', '', true), {raw: '\\[ a \\\\] b \\]', text: 'a \\\\] b', display: true});
  assert.equal(inlineMath('\\(x\\)', '', false), null);
  assert.equal(inlineMath('$x$', 'a'), null);
});

test('a formula becomes MathML with real mathematical characters', () => {
  const space = build('\\mathbb{R}^3');
  assert.equal(space.name, 'math');
  assert.equal(space.namespace, 'http://www.w3.org/1998/Math/MathML');
  assert.ok(names(space).includes('msup'));
  assert.equal(text(space), 'ℝ3');
  const display = build('\\frac{a}{b} + \\sqrt{x}', true);
  assert.equal(display.attributes.display, 'block');
  assert.ok(['mfrac', 'msqrt'].every(name => names(display).includes(name)));
  const matrix = build('\\begin{pmatrix} 1 & 0 \\\\ 0 & 1 \\end{pmatrix}', true);
  assert.ok(['mtable', 'mtr', 'mtd'].every(name => names(matrix).includes(name)));
  // A numbered environment keeps the slot its number is written into.
  assert.ok(names(build('\\begin{equation} x = 1 \\end{equation}', true)).includes('span'));
});

test('colours and boxes are applied as styles and never as markup', () => {
  const coloured = build('\\textcolor{red}{x} + \\boxed{y}');
  const styled = [];
  (function walk(node) { if (node.text === undefined) { if (Object.keys(node.style).length) styled.push(node.style); assert.equal(node.attributes.style, undefined); node.children.forEach(walk); } })(coloured);
  assert.ok(styled.some(style => style.color === 'red' || style.color === '#ff0000'), JSON.stringify(styled));
});

test('commands that need trust, links, identifiers and runaway input are refused', () => {
  for (const tex of ['\\href{javascript:alert(1)}{x}', '\\url{https://example.org}', '\\includegraphics{https://example.org/x.png}',
    '\\class{btn}{x}', '\\style{background:url(https://example.org)}{x}', '\\id{chat-thread}{x}', '\\data{a=b}{x}', '\\ref{eq1}',
    '\\frac{a}{', '\\notacommand{x}', 'x'.repeat(8001)])
    assert.throws(() => build(tex), undefined, tex);
  // A label names an equation; it must not put an id from a document into the page.
  const labelled = build('x = 1 \\label{chat-thread}');
  (function walk(node) { if (node.text === undefined) { assert.equal(node.attributes.id, undefined); assert.equal(node.attributes.href, undefined); node.children.forEach(walk); } })(labelled);
  const started = performance.now();
  assert.throws(() => build('\\def\\a{\\a\\a}\\a'));
  assert.throws(() => build('{'.repeat(4000) + 'x' + '}'.repeat(4000)));
  assert.ok(performance.now() - started < 2000);
});

test('answers kept from before the server marked them still show their formulas', () => {
  assert.equal(writtenByModel({model_markdown: true, retrieval_mode: 'focused'}), true);
  assert.equal(writtenByModel({model_markdown: false, retrieval_mode: 'global'}), false);
  for (const mode of ['focused', 'graph-only']) assert.equal(writtenByModel({retrieval_mode: mode}), true);
  for (const mode of ['global', 'catalog', 'enumeration', 'intersection', undefined]) assert.equal(writtenByModel({retrieval_mode: mode}), false);
});

test('placeholders are replaced in place and unreadable TeX stays visible as code', () => {
  const made = fakeDocument();
  const code = (tex, display, parent) => ({textContent: tex, parentElement: parent, classList: {contains: name => name === 'math-display' && display},
    removeAttribute(name) { this.removed = name; }, replaceWith(node) { this.replaced = node; }});
  const paragraph = {tagName: 'P', childNodes: [1], replaceWith(node) { this.replaced = node; }};
  const sentence = {tagName: 'P', childNodes: [1, 2, 3]};
  const block = code('E = mc^2', true, paragraph), inline = code('x^2', false, sentence), within = code('a+b', true, sentence), broken = code('\\frac{', false, sentence);
  renderMath({querySelectorAll: selector => selector === 'code.math-tex' ? [block, inline, within, broken] : []}, 'Fórmula', made);
  assert.equal(paragraph.replaced.name, 'div');
  assert.deepEqual({...paragraph.replaced.attributes}, {role: 'region', 'aria-label': 'Fórmula'});
  assert.equal(paragraph.replaced.children[0].name, 'math');
  assert.equal(inline.replaced.name, 'math');
  assert.equal(within.replaced.attributes.display, 'block');
  assert.equal(broken.replaced, undefined);
  assert.equal(broken.removed, 'class');
});
