/* Small DOM substitute for executing panel functions without a browser framework.
 * Python's stdlib HTMLParser parses the actual generated HTML; Node supplies the
 * element operations used by these functions. It does not simulate layout.
 */
const {spawnSync} = require('node:child_process');
const parser = String.raw`
import json, sys
from html.parser import HTMLParser
class Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "fragment", "attrs": {}, "children": []}
        self.stack = [self.root]
    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in {"input", "br", "hr", "img", "meta", "link"}:
            self.stack.append(node)
    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break
    def handle_data(self, text):
        self.stack[-1]["children"].append(text)
tree = Tree()
tree.feed(sys.stdin.read())
print(json.dumps(tree.root["children"]))
`;

class Element {
  constructor(tag = 'div', attrs = {}, children = []) {
    this.tagName = tag;
    this.attributes = {...attrs};
    this.children = children;
    this.value = tag === 'textarea' ? this.textContent : (attrs.value || '');
    this.checked = Object.hasOwn(attrs, 'checked');
    this.classList = {
      add: name => this._setClass(name, true),
      remove: name => this._setClass(name, false),
      contains: name => this.className.split(/\s+/).includes(name),
      toggle: (name, force) => this._setClass(name, force ?? !this.classList.contains(name)),
    };
  }
  _setClass(name, enabled) {
    const names = new Set(this.className.split(/\s+/).filter(Boolean));
    if (enabled) names.add(name); else names.delete(name);
    this.className = [...names].join(' ');
    return enabled;
  }
  get className() { return this.attributes.class || ''; }
  set className(value) { this.attributes.class = value; }
  get textContent() { return this.children.map(child => typeof child === 'string' ? child : child.textContent).join(''); }
  set textContent(text) { this.children = [String(text)]; }
  set innerHTML(html) {
    const python = process.env.MOHOBOT_TEST_PYTHON;
    if (!python) throw new Error('MOHOBOT_TEST_PYTHON must be set to the parent Python sys.executable');
    const parsed = spawnSync(python, ['-X', 'utf8', '-c', parser], {
      input: html, encoding: 'utf8', timeout: 10000,
    });
    if (parsed.error) throw new Error(`HTML parser failed to start: ${parsed.error.message}`, {cause: parsed.error});
    if (parsed.status !== 0) throw new Error(`HTML parser failed (status ${parsed.status}, signal ${parsed.signal}): ${parsed.stderr}`);
    const element = node => typeof node === 'string' ? node : new Element(node.tag, node.attrs, node.children.map(element));
    this.children = JSON.parse(parsed.stdout).map(element);
  }
  descendants() {
    return this.children.filter(child => typeof child !== 'string').flatMap(child => [child, ...child.descendants()]);
  }
}

function createDOM(ids) {
  const roots = new Map(ids.map(id => [id, new Element('div', {id})]));
  return {
    getElementById(id) {
      for (const root of roots.values()) {
        if (root.attributes.id === id) return root;
        const found = root.descendants().find(node => node.attributes.id === id);
        if (found) return found;
      }
      return null;
    },
  };
}
module.exports = {Element, createDOM};
