import { msg, useLocale } from '@/lib/i18n'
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
  useLocale()
  const query = useQuery({ queryKey: ['distribution'], queryFn: () => api.distribution() })
  const info = query.data
  return (
    <>
      <QueryError error={query.error} />
      {query.isPending && <LoadingState>{msg('common.loadingBuildVersion')}</LoadingState>}
      {info && (
        <Section title="QRS">
          <DescriptionTable
            columns={2}
            rows={[
              [msg('common.product'), info.name],
              [msg('common.installedVersion'), <code>{info.version}</code>],
              [
                msg('common.publicSource'),
                <a className="underline" href={info.repository}>
                  Sven-LI-sankyuu/QRS
                </a>,
              ],
              [msg('common.codeLicense'), info.code_license],
              [msg('common.documentationLicense'), info.documentation_license],
              [
                msg('common.commercialLicensing'),
                <a className="underline" href={info.contact}>
                  {msg('common.maintainerProfile')}
                </a>,
              ],
            ]}
          />
        </Section>
      )}
      <Section title={msg('common.languageSupport')}>
        <DataTable
          columns={[
            { accessorKey: 'language', header: msg('common.language') },
            { accessorKey: 'application', header: msg('common.application') },
            { accessorKey: 'website', header: msg('common.website') },
            { accessorKey: 'documentation', header: msg('terms.documentation') },
          ]}
          data={[
            {
              language: msg('common.simplifiedChinese'),
              application: msg('common.supported'),
              website: msg('common.supported'),
              documentation: msg('common.supported'),
            },
            ...['English', '日本語', '한국어'].map((language) => ({
              language,
              application: msg('common.partiallyTranslated'),
              website: language === 'English' ? msg('common.supported') : msg('common.partiallyTranslated'),
              documentation: msg('common.originalInChinese'),
            })),
          ]}
        />
      </Section>
      <Section title={msg('common.thirdPartyCreditsAndLicenses')}>
        <MarkdownDoc source={publicLinks(notices)} />
      </Section>
      <Section title={msg('common.fullLicenseText')}>
        <ThirdPartyLicenses />
        <details>
          <summary className="cursor-pointer text-sm font-medium">GNU AGPL 3.0</summary>
          <pre className="mt-4 whitespace-pre-wrap text-xs leading-6">{license}</pre>
        </details>
      </Section>
      <Section title={msg('common.licenseScopeAndPermittedUse')}>
        <MarkdownDoc source={publicLinks(commercial)} />
      </Section>
    </>
  )
}
