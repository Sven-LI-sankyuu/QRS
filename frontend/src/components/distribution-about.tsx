/** 产品信息与根目录致谢共用原文，许可全文随前端构建离线保留。 */
import { useQuery } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, LoadingState, QueryError, Section } from '@/components/domain'
import { MarkdownDoc } from '@/components/markdown-doc'
import { ThirdPartyLicenses } from '@/components/third-party-licenses'
import notices from '../../../THIRD_PARTY_NOTICES.md?raw'
import license from '../../../LICENSE?raw'
import commercial from '../../../COMMERCIAL.md?raw'
import { api } from '@/lib/api'

const repository = 'https://github.com/Sven-LI-sankyuu/QRS'

/** 根目录相对链接在产品中指向同一份公开仓库文件。 */
function publicLinks(source: string): string {
  return source.replace(/\]\((?!https?:|#)([^)]+)\)/g, `](${repository}/blob/main/$1)`)
}

export function DistributionAbout() {
  const query = useQuery({ queryKey: ['distribution'], queryFn: () => api.distribution() })
  const info = query.data
  return (
    <>
      <QueryError error={query.error} />
      {query.isPending && <LoadingState>正在读取构建版本…</LoadingState>}
      {info && <Section title="QRS">
        <DescriptionTable columns={2} rows={[
          ['产品', info.name],
          ['安装版本', <code>{info.version}</code>],
          ['公开源码', <a className="underline" href={info.repository}>Sven-LI-sankyuu/QRS</a>],
          ['代码许可', info.code_license],
          ['文档许可', info.documentation_license],
          ['商业授权联系', <a className="underline" href={info.contact}>维护者公开主页</a>],
        ]} />
      </Section>}
      <Section title="语言支持">
        <DataTable columns={[
          { accessorKey: 'language', header: '语言' },
          { accessorKey: 'application', header: '应用' },
          { accessorKey: 'website', header: '品牌页' },
          { accessorKey: 'documentation', header: '文档' },
        ]} data={[
          { language: '中文', application: '已支持', website: '已支持', documentation: '已支持' },
          ...['English', '日本語', '한국어'].map((language) => ({
            language, application: '待支持', website: '待支持', documentation: '待支持',
          })),
        ]} />
      </Section>
      <Section title="第三方项目致谢与许可告知">
        <MarkdownDoc source={publicLinks(notices)} />
      </Section>
      <Section title="许可全文">
        <ThirdPartyLicenses />
        <details>
          <summary className="cursor-pointer text-sm font-medium">GNU AGPL 3.0</summary>
          <pre className="mt-4 whitespace-pre-wrap text-xs leading-6">{license}</pre>
        </details>
      </Section>
      <Section title="授权范围与用途声明">
        <MarkdownDoc source={publicLinks(commercial)} />
      </Section>
    </>
  )
}
