/** 检索、大纲与正文共用 Markdown 语法树和锚点规则，保留中文并消除重名。 */
import { unified } from 'unified'
import remarkParse from 'remark-parse'
import remarkGfm from 'remark-gfm'

type MarkdownNode = {
  type: string
  value?: string
  alt?: string
  depth?: number
  lang?: string
  children?: MarkdownNode[]
  data?: { hProperties?: Record<string, unknown> }
}

export type DocHeading = { id: string; title: string; depth: number }
export type DocSection = { title: string; id: string; text: string }
const parser = unified().use(remarkParse).use(remarkGfm)

/** 提取行内格式中的可见文字，图片使用替代文本。 */
function nodeText(node: MarkdownNode): string {
  return node.value ?? node.alt ?? node.children?.map(nodeText).join('') ?? ''
}

/** 按正文顺序为标题分配唯一 ID，重名以及后缀本身的冲突均继续递增。 */
function assignHeadingIds(tree: MarkdownNode): DocHeading[] {
  const used = new Set<string>()
  const headings: DocHeading[] = []
  function visit(node: MarkdownNode) {
    if (node.type === 'heading') {
      const title = nodeText(node).trim()
      const base =
        title
          .normalize('NFKC')
          .toLowerCase()
          .replace(/[^\p{L}\p{N}\p{M}\s_-]/gu, '')
          .trim()
          .replace(/\s+/g, '-') || 'section'
      let id = base
      let suffix = 1
      while (used.has(id)) id = `${base}-${suffix++}`
      used.add(id)
      node.data = { ...node.data, hProperties: { ...node.data?.hProperties, id } }
      headings.push({ id, title, depth: node.depth! })
    }
    node.children?.forEach(visit)
  }
  visit(tree)
  return headings
}

/** 渲染器插件与独立索引解析使用同一个锚点分配函数。 */
export function remarkHeadingIds() {
  return (tree: MarkdownNode) => {
    assignHeadingIds(tree)
  }
}

export function parseHeadings(source: string): DocHeading[] {
  return assignHeadingIds(parser.parse(source) as MarkdownNode)
}

/** 检索正文与标题共用语法树；代码、段落和表格保留可见文本，图表源码排除。 */
export function parseSections(source: string): DocSection[] {
  const tree = parser.parse(source) as MarkdownNode
  assignHeadingIds(tree)
  const sections: DocSection[] = []
  for (const node of tree.children ?? []) {
    if (node.type === 'heading') {
      sections.push({ title: nodeText(node), id: String(node.data?.hProperties?.id), text: '' })
    } else if (node.type !== 'html' && !(node.type === 'code' && node.lang === 'mermaid')) {
      const section = sections.at(-1)
      if (section) section.text += `${nodeText(node)}\n`
    }
  }
  return sections
}

/** 将 GitHub 提示标记转换为语义属性，正文仍沿用标准 Markdown 渲染。 */
export function remarkCallouts() {
  return (tree: MarkdownNode) => {
    function visit(node: MarkdownNode) {
      const first = node.children?.[0]?.children?.[0]
      if (node.type === 'blockquote' && first?.type === 'text') {
        const match = first.value?.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING)\](?:\r?\n|$)/)
        if (match) {
          first.value = first.value!.slice(match[0].length)
          node.data = { ...node.data, hProperties: { 'data-callout': match[1] } }
        }
      }
      node.children?.forEach(visit)
    }
    visit(tree)
  }
}
