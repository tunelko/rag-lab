// LaTeX in Markdown, rendered as MathML: no inline styles in markup and no HTML strings, so the page's
// Content-Security-Policy and the Markdown sanitizer stay as strict as before.
import temml from './vendor/temml/temml.mjs';

const MATHML='http://www.w3.org/1998/Math/MathML';
const LIMIT=8000; // characters of TeX in one formula
// Untrusted input: no \href, \includegraphics, \class or \style; bounded macro expansion and box sizes.
const OPTIONS={trust:false,strict:false,throwOnError:true,annotate:false,wrap:'none',maxExpand:1000,maxSize:[25,25]};
const ELEMENTS=new Set(['math','mrow','mi','mo','mn','ms','mtext','mspace','mpadded','mphantom','mfrac','msqrt','mroot','msub','msup','msubsup',
  'munder','mover','munderover','mmultiscripts','mprescripts','none','mtable','mtr','mtd','mstyle','menclose','merror']);
const ATTRIBUTES=new Set(['display','displaystyle','scriptlevel','mathvariant','mathsize','mathcolor','mathbackground','width','height','depth','voffset',
  'lspace','rspace','stretchy','fence','form','separator','symmetric','largeop','movablelimits','minsize','maxsize','linethickness','linebreak','notation',
  'accent','accentunder','columnalign','rowalign','columnspacing','rowspacing','columnlines','rowlines','frame','dir']);
const escape=text=>text.replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const holder=(text,display)=>`<code class="math-tex${display?' math-display':''}">${escape(text)}</code>`;

// Index of `closer` from `from`, skipping TeX escapes; -1 when a blank line, a code span or the end comes first.
function closing(src,from,closer){
  const escaped=closer[0]==='\\';
  for(let index=from;index<src.length;index++){
    const char=src[index];
    if(char==='\\'){if(escaped&&src.startsWith(closer,index))return index;index++;continue;}
    if(char==='\n'){let next=index+1;while(src[next]===' '||src[next]==='\t')next++;if(src[next]==='\n')return -1;continue;}
    // A price followed later by `$code$` must not swallow the text in between.
    if(char==='`')return -1;
    if(!escaped&&src.startsWith(closer,index))return index;
  }
  return -1;
}

// `src` begins at a candidate delimiter; `previous` is the character before it.
// Dollars follow pandoc's rule, so prices are left alone: no space after the opening one, no space before the
// closing one, no digit after it, and no letter or digit glued in front ("US$5").
export function inlineMath(src,previous='',tex=false){
  if(src[0]==='$'){
    if(/[\p{L}\p{N}$\\]/u.test(previous))return null;
    if(src[1]==='$'){
      const end=closing(src,2,'$$'),text=end<0?'':src.slice(2,end).trim();
      return text?{raw:src.slice(0,end+2),text,display:true}:null;
    }
    if(src.length<3||/\s/.test(src[1]))return null;
    const end=closing(src,1,'$');
    if(end<2||/\s/.test(src[end-1])||/\d/.test(src[end+1]||''))return null;
    return {raw:src.slice(0,end+1),text:src.slice(1,end),display:false};
  }
  if(tex&&src[0]==='\\'&&(src[1]==='('||src[1]==='[')){
    const display=src[1]==='[',end=closing(src,2,display?'\\]':'\\)'),text=end<0?'':src.slice(2,end).trim();
    return text?{raw:src.slice(0,end+2),text,display}:null;
  }
  return null;
}

// A display formula alone on its lines: $$…$$ or, when `tex`, \[…\].
export function blockMath(src,tex=false){
  const indent=/^ {0,3}/.exec(src)[0].length;
  const closer=src.startsWith('$$',indent)?'$$':tex&&src.startsWith('\\[',indent)?'\\]':'';
  if(!closer)return null;
  const end=closing(src,indent+2,closer);
  if(end<0)return null;
  const rest=/^[ \t]*(?:\n+|$)/.exec(src.slice(end+2)),text=src.slice(indent+2,end).trim();
  return rest&&text?{raw:src.slice(0,end+2+rest[0].length),text}:null;
}

// Whether an answer is the model's own Markdown. The server says so; an answer kept from before it did is
// recognised by its route: focused and graph-only answers are the ones a model writes freely.
export const writtenByModel=metrics=>metrics.model_markdown??['focused','graph-only'].includes(metrics.retrieval_mode);

// A marked extension. `mode` is 'dollar' ($…$ and $$…$$) or 'tex' (also \(…\) and \[…\]).
// 'tex' is only for Markdown written by a model: elsewhere a backslash before a bracket is an escaped bracket.
export function mathExtension(mode){
  const tex=mode==='tex',inline=tex?/\$|\\[([]/:/\$/,block=tex?/(?:^|\n) {0,3}(?:\$\$|\\\[)/:/(?:^|\n) {0,3}\$\$/;
  return {extensions:[
    {name:'mathBlock',level:'block',
      start(src){const found=block.exec(src);return found?found.index+(found[0][0]==='\n'?1:0):undefined;},
      tokenizer(src){const found=blockMath(src,tex);return found?{type:'mathBlock',raw:found.raw,text:found.text}:undefined;},
      renderer(token){return `<p>${holder(token.text,true)}</p>\n`;}},
    {name:'mathInline',level:'inline',
      start(src){const index=src.search(inline);return index<0?undefined:index;},
      tokenizer(src,tokens){
        const found=inlineMath(src,tokens.at(-1)?.raw.at(-1)||'',tex);
        return found?{type:'mathInline',raw:found.raw,text:found.text,display:found.display}:undefined;
      },
      renderer(token){return holder(token.text,token.display);}},
  ]};
}

// Temml's node tree for a formula. Throws when the TeX is not valid or uses a command that needs trust.
export function mathTree(tex,display=false){
  if(tex.length>LIMIT)throw new RangeError('Formula too long.');
  const tree=temml.__renderToMathMLTree(tex,{...OPTIONS,displayMode:display});
  if(tree?.type!=='math')throw new TypeError('Unexpected formula.');
  return tree;
}

function inlineStyle(element,property,value){
  // Lengths, colours and keywords only: nothing that could load a resource.
  if(/url|image|expression|@|\\/i.test(String(value)))throw new TypeError('Unexpected style.');
  element.style[property]=value;
}

// DOM nodes for a Temml tree, built element by element from fixed lists. Styles go through the CSS object model,
// which the page's style policy allows, and anything outside the lists refuses the whole formula.
export function buildMath(node,doc=document){
  if(typeof node.text==='string'&&!node.children)return doc.createTextNode(node.text);
  const children=()=>(node.children||[]).map(child=>buildMath(child,doc));
  if(typeof node.type!=='string'){
    if(Array.isArray(node.children)&&!('attributes' in node)){const fragment=doc.createDocumentFragment();fragment.append(...children());return fragment;}
    // The slot where the style sheet writes an equation number: the one HTML element Temml emits untrusted.
    const numbering=node.classes?.length===1&&node.classes[0]==='tml-eqn'&&!node.children?.length&&!Object.keys(node.attributes||{}).length&&!Object.keys(node.style||{}).length;
    if(!numbering)throw new TypeError('Unsupported formula content.');
    const slot=doc.createElement('span');slot.setAttribute('class','tml-eqn');return slot;
  }
  if(!ELEMENTS.has(node.type))throw new TypeError(`Unsupported element: ${node.type}`);
  const element=doc.createElementNS(MATHML,node.type);
  for(const [name,value] of Object.entries(node.attributes||{})){
    if(name==='style')for(const rule of String(value).split(';')){const [property,...rest]=rule.split(':');if(rest.length)inlineStyle(element,property.trim().replace(/-([a-z])/g,(_,letter)=>letter.toUpperCase()),rest.join(':').trim());}
    else if(ATTRIBUTES.has(name))element.setAttribute(name,String(value));
  }
  const classes=(node.classes||[]).filter(Boolean).join(' ');
  if(classes)element.setAttribute('class',classes);
  for(const [property,value] of Object.entries(node.style||{}))inlineStyle(element,property,value);
  element.append(...children());
  return element;
}

// Replace the placeholders left by the extension with MathML. TeX this renderer does not accept stays as code.
export function renderMath(root,label='',doc=document){
  for(const code of root.querySelectorAll('code.math-tex')){
    const display=code.classList.contains('math-display');
    let math;
    try{math=buildMath(mathTree(code.textContent,display),doc);}catch{code.removeAttribute('class');continue;}
    const paragraph=code.parentElement;
    if(display&&paragraph?.tagName==='P'&&paragraph.childNodes.length===1){
      // Wide formulas scroll inside their own region, like tables.
      const block=doc.createElement('div');block.className='markdown-math';block.tabIndex=0;block.setAttribute('role','region');block.setAttribute('aria-label',label);
      block.append(math);paragraph.replaceWith(block);
    }else code.replaceWith(math);
  }
}
