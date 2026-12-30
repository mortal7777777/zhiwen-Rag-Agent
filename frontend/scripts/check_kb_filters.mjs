/** 知识库文档筛选/分面纯逻辑检查（无浏览器/后端，Node 直接跑）。 */
import {
  UNCATEGORIZED,
  buildFacets,
  collectCategoryStats,
  collectTagStats,
  filterDocuments,
  keywordTokens,
  matchesTags,
  parseTagList,
} from '../src/utils/kbFilters.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

const docs = [
  {
    name: 'a.md',
    relative_path: 'a.md',
    category: '马列毛',
    tags: '经典, 精读',
    auto_tags: '哲学',
    description: '资本论导读',
  },
  {
    name: 'b.pdf',
    relative_path: 'sub/b.pdf',
    category: '马列毛',
    tags: '经典',
    auto_tags: '',
    description: '',
  },
  {
    name: 'c.txt',
    relative_path: 'c.txt',
    category: '',
    tags: '',
    auto_tags: '奥修',
    description: '',
  },
]
const metas = { 'c.txt': { notes: '灵性笔记' } }

console.log('知识库筛选纯逻辑检查')

check('中文/英文逗号与换行拆分', parseTagList('A，B\nC, A').join(',') === 'A,B,C')
check('空关键词分词为空', keywordTokens('  ').length === 0)

{
  const out = filterDocuments(docs, { tags: ['经典'], metas })
  check('标签 AND 筛选', out.map((d) => d.relative_path).join(',') === 'a.md,sub/b.pdf')
  check('多标签需全部命中', filterDocuments(docs, { tags: ['经典', '精读'], metas }).length === 1)
  check(
    'AI 标签参与标签筛选',
    filterDocuments(docs, { tags: ['哲学'], metas }).map((d) => d.relative_path).join(',') === 'a.md',
  )
  check('人工+AI 标签混合多选按 AND', filterDocuments(docs, { tags: ['经典', '哲学'], metas }).length === 1)
}

{
  const out = filterDocuments(docs, { category: UNCATEGORIZED, metas })
  check('未分类筛选', out.length === 1 && out[0].relative_path === 'c.txt')
}

{
  const out = filterDocuments(docs, { keyword: '马列 经典', metas })
  check('关键词多词 AND 且覆盖标签', out.length === 2, String(out.length))
  check('关键词命中 AI 标签', filterDocuments(docs, { keyword: '奥修', metas }).length === 1)
  check('关键词命中备注', filterDocuments(docs, { keyword: '灵性', metas }).length === 1)
}

{
  const facets = buildFacets(docs, { tags: ['经典'], metas })
  const byValue = Object.fromEntries(facets.categories.map((c) => [c.value, c.count]))
  check('分类计数按标签过滤', byValue['马列毛'] === 2 && byValue[UNCATEGORIZED] === undefined)
  const tags = Object.fromEntries(facets.tags.map((t) => [t.value, t.count]))
  check('标签计数按分类过滤', tags['精读'] === 1 && tags['经典'] === 2)
  check('AI 标签进入标签选项', tags['哲学'] === 1 && tags['奥修'] === 1)
}

{
  const facets = buildFacets(docs, { category: '马列毛', metas })
  const tags = Object.fromEntries(facets.tags.map((t) => [t.value, t.count]))
  check('标签选项限定在当前分类结果内', !('奥修' in tags))
  check('分类结果内的人工与 AI 标签都展示', tags['经典'] === 2 && tags['哲学'] === 1)
  const aiFlags = Object.fromEntries(facets.tags.map((t) => [t.value, t.ai]))
  check('AI 来源标签带 ai 标记', aiFlags['哲学'] === true && aiFlags['经典'] === false)
}

{
  const facets = buildFacets(docs, { category: '马列毛', tags: ['精读'], metas })
  const tags = Object.fromEntries(facets.tags.map((t) => [t.value, t.count]))
  check('已选标签在结果内正常计数', tags['精读'] === 1)
  const cats = Object.fromEntries(facets.categories.map((c) => [c.value, c.count]))
  check('已选分类不在其他筛选下仍保留', cats['马列毛'] === 1)
}

{
  const facets = buildFacets(docs, { category: '马列毛', tags: ['奥修'], metas })
  const tags = Object.fromEntries(facets.tags.map((t) => [t.value, t.count]))
  check('结果集外的已选标签保留为 0 计数（可取消）', tags['奥修'] === 0)
}

{
  check('matchesTags 空条件恒真', matchesTags(docs[2], {}, []))
  check('matchesTags 命中人工标签', matchesTags(docs[0], {}, ['经典']))
  check('matchesTags 命中 AI 标签', matchesTags(docs[0], {}, ['哲学']))
}

{
  const cats = collectCategoryStats(docs, metas)
  check('全库分类统计含未分类且排序在后', cats[cats.length - 1].value === UNCATEGORIZED)
  const tags = collectTagStats(docs, metas)
  check('全库标签统计按次数排序', tags[0].value === '经典' && tags[0].count === 2)
}

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过：知识库筛选/分面逻辑符合预期。')
