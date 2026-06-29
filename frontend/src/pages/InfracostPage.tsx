import React, { useMemo, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Box from '@cloudscape-design/components/box';
import FormField from '@cloudscape-design/components/form-field';
import Table from '@cloudscape-design/components/table';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Alert from '@cloudscape-design/components/alert';
import Input from '@cloudscape-design/components/input';
import Link from '@cloudscape-design/components/link';
import Select from '@cloudscape-design/components/select';
import { ResponsiveContainer, BarChart, Bar, CartesianGrid, XAxis, YAxis, Tooltip, PieChart, Pie, Cell, Legend } from 'recharts';
import { NavigationPanel } from '../components/NavigationPanel';
import { apiClient } from '../services/api/apiClient';
import type { IacAnalysisResponse, IacSimulationResponse } from '../types/platform';

const COLORS = ['#0f766e', '#2563eb', '#f59e0b', '#dc2626', '#7c3aed', '#059669'];
const MAX_PROJECT_UPLOAD_BYTES = 5 * 1024 * 1024 * 1024;
const MAX_TEMPLATE_UPLOAD_BYTES = 10 * 1024 * 1024;

function formatCurrency(value: number) {
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(value || 0);
}

function formatFileSize(bytes: number) {
  if (bytes >= 1024 * 1024 * 1024) {
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }
  if (bytes < 1024 * 1024) {
    return `${Math.round(bytes / 1024)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function InfracostPage() {
  const [projectFile, setProjectFile] = useState<File | null>(null);
  const [templateFile, setTemplateFile] = useState<File | null>(null);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [analysis, setAnalysis] = useState<IacAnalysisResponse | null>(null);
  const [simulation, setSimulation] = useState<IacSimulationResponse | null>(null);
  const [policies, setPolicies] = useState<Array<{ name: string; rule: string; threshold: number; action: string }>>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [region, setRegion] = useState('us-east-1');
  const [currency, setCurrency] = useState('USD');
  const [s3Url, setS3Url] = useState('');
  const [templateS3Url, setTemplateS3Url] = useState('');
  const [serviceScenario, setServiceScenario] = useState('');
  const [scaleMultiplier, setScaleMultiplier] = useState('2');

  const topServiceData = useMemo(() => analysis?.summary.by_service.slice(0, 8) || [], [analysis]);
  const topRegionData = useMemo(() => analysis?.summary.by_region.slice(0, 6) || [], [analysis]);
  const architecture = analysis?.architecture ?? {
    nodes: [],
    edges: [],
    service_overlays: [],
    stats: { node_count: 0, edge_count: 0, high_risk_nodes: 0, monthly_cost: 0 },
    mermaid: '',
    svg: '',
  };
  const architectureDependencies = useMemo(() => architecture.edges.slice(0, 12), [architecture]);
  const architectureOverlays = useMemo(() => architecture.service_overlays.slice(0, 8), [architecture]);

  const analyzeUpload = async () => {
    if (!projectFile && !s3Url.trim()) {
      setError('Select a local project file or provide an S3 object URL first.');
      return;
    }
    if (projectFile && projectFile.size > MAX_PROJECT_UPLOAD_BYTES) {
      setError(`The selected project archive is ${formatFileSize(projectFile.size)}. Keep project uploads under ${formatFileSize(MAX_PROJECT_UPLOAD_BYTES)}.`);
      return;
    }
    if (templateFile && templateFile.size > MAX_TEMPLATE_UPLOAD_BYTES) {
      setError(`The Excel template is ${formatFileSize(templateFile.size)}. Keep template uploads under ${formatFileSize(MAX_TEMPLATE_UPLOAD_BYTES)}.`);
      return;
    }
    setLoading(true);
    setError('');
    setSimulation(null);
    try {
      const result = s3Url.trim()
        ? await apiClient.analyzeInfrastructureFromS3(
            {
              s3Url: s3Url.trim(),
              templateS3Url: templateS3Url.trim() || undefined,
              assumptions: { region, currency },
            },
            setUploadProgress,
          )
        : await apiClient.uploadInfrastructureProject(
            {
              file: projectFile!,
              templateFile,
              assumptions: { region, currency },
            },
            setUploadProgress,
          );
      setAnalysis(result);
      setPolicies(await apiClient.getInfracostPolicies());
    } catch (err: any) {
      setError(err.message || 'Failed to analyze infrastructure project');
    } finally {
      setLoading(false);
    }
  };

  const runSimulation = async () => {
    if (!analysis) return;
    const result = await apiClient.simulateInfrastructureAnalysis(analysis.analysis_id, {
      service: serviceScenario || undefined,
      scale_multiplier: Number(scaleMultiplier),
      traffic_growth_multiplier: Number(scaleMultiplier),
    });
    setSimulation(result);
  };

  const generateReports = async () => {
    if (!analysis) return;
    const reports = await apiClient.generateInfrastructureReports(analysis.analysis_id);
    setAnalysis({ ...analysis, reports });
  };

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">Infrastructure Cost Intelligence</p>
            <h1 className="platform-page__title">Analyze Terraform, CDK, CloudFormation, and IaC archives with a cleaner review workspace</h1>
            <p className="platform-page__description">
              Upload a local project bundle or point the platform at a ZIP already stored in S3, then review estimated cost, detected resources, policy signals, and exportable reports in one aligned workspace.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Project uploads up to 5 GB</span>
              <span className="platform-chip">S3 direct analysis supported</span>
              <span className="platform-chip">CSV, XLSX, PDF export ready</span>
            </div>
          </div>

          {error ? <Alert type="error">{error}</Alert> : null}

          <div className="platform-panel">
            <SpaceBetween size="m">
              <div className="platform-section-copy">
                <h2>Project intake</h2>
                <p>
                  Upload Terraform/CDK ZIPs, CloudFormation templates, Kubernetes manifests, or IaC repositories for recursive parsing, AWS resource detection, pricing analysis, and template-aware report export. You can also point the platform to an existing S3 ZIP URL and let the backend analyze it directly.
                </p>
              </div>
              <Box variant="p" color="text-body-secondary">
                Upload Terraform/CDK ZIPs, CloudFormation templates, Kubernetes manifests, or IaC repositories for recursive parsing, AWS resource detection, pricing analysis, and template-aware report export. You can also point the platform to an existing S3 ZIP URL and let the backend analyze it directly.
              </Box>
              <ColumnLayout columns={4}>
                <FormField label="Project upload" description={`ZIPs up to ${formatFileSize(MAX_PROJECT_UPLOAD_BYTES)} are uploaded directly to secure object storage before analysis starts.`}>
                  <input
                    type="file"
                    accept=".zip,.tf,.json,.yaml,.yml,.ts,.py,.java"
                    onChange={(event) => {
                      const file = event.target.files?.[0] || null;
                      setProjectFile(file);
                      if (file && file.size > MAX_PROJECT_UPLOAD_BYTES) {
                        setError(`The selected project archive is ${formatFileSize(file.size)}. Keep project uploads under ${formatFileSize(MAX_PROJECT_UPLOAD_BYTES)}.`);
                      } else {
                        setError('');
                      }
                    }}
                  />
                </FormField>
                <FormField label="S3 object URL" description="Optional alternative to local upload. Supports s3://bucket/key and standard S3 HTTPS URLs.">
                  <Input value={s3Url} placeholder="s3://my-bucket/aws-cost-analytics.zip" onChange={({ detail }) => setS3Url(detail.value)} />
                </FormField>
                <FormField label="Excel report template" description={`Optional template limit: ${formatFileSize(MAX_TEMPLATE_UPLOAD_BYTES)}.`}>
                  <input
                    type="file"
                    accept=".xlsx"
                    onChange={(event) => {
                      const file = event.target.files?.[0] || null;
                      setTemplateFile(file);
                      if (file && file.size > MAX_TEMPLATE_UPLOAD_BYTES) {
                        setError(`The selected Excel template is ${formatFileSize(file.size)}. Keep template uploads under ${formatFileSize(MAX_TEMPLATE_UPLOAD_BYTES)}.`);
                      } else if (!projectFile || projectFile.size <= MAX_PROJECT_UPLOAD_BYTES) {
                        setError('');
                      }
                    }}
                  />
                </FormField>
                <FormField label="Template S3 URL" description="Optional Excel template location in S3 when you want backend-only analysis.">
                  <Input value={templateS3Url} placeholder="s3://my-bucket/templates/infracost-template.xlsx" onChange={({ detail }) => setTemplateS3Url(detail.value)} />
                </FormField>
              </ColumnLayout>
              <ColumnLayout columns={2}>
                <FormField label="Default region">
                  <Input value={region} onChange={({ detail }) => setRegion(detail.value)} />
                </FormField>
                <FormField label="Currency">
                  <Input value={currency} onChange={({ detail }) => setCurrency(detail.value)} />
                </FormField>
              </ColumnLayout>
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" onClick={analyzeUpload} loading={loading}>
                  Analyze infrastructure
                </Button>
                <Box color="text-body-secondary">Upload and analysis progress: {uploadProgress}%</Box>
              </SpaceBetween>
              {projectFile ? <Alert type="info">Selected project: {projectFile.name} ({formatFileSize(projectFile.size)})</Alert> : null}
              {s3Url.trim() ? <Alert type="info">S3 source: {s3Url.trim()}</Alert> : null}
              {templateFile ? <Alert type="info">Selected template: {templateFile.name} ({formatFileSize(templateFile.size)})</Alert> : null}
              {templateS3Url.trim() ? <Alert type="info">Template S3 source: {templateS3Url.trim()}</Alert> : null}
            </SpaceBetween>
          </div>

          {analysis ? (
            <>
              <div className="platform-grid platform-grid--metrics">
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">Monthly estimate</div>
                  <div className="platform-stat-card__value">{formatCurrency(analysis.summary.total_monthly_cost)}</div>
                  <div className="platform-stat-card__meta">Current modeled infrastructure run-rate.</div>
                </div>
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">Daily estimate</div>
                  <div className="platform-stat-card__value">{formatCurrency(analysis.summary.total_daily_cost)}</div>
                  <div className="platform-stat-card__meta">Normalized daily burn from the parsed architecture.</div>
                </div>
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">Yearly estimate</div>
                  <div className="platform-stat-card__value">{formatCurrency(analysis.summary.total_yearly_cost)}</div>
                  <div className="platform-stat-card__meta">Projected annualized spend at current sizing.</div>
                </div>
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">Resources parsed</div>
                  <div className="platform-stat-card__value">{analysis.resource_count}</div>
                  <div className="platform-stat-card__meta">{analysis.project_types.join(', ')}</div>
                </div>
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">Architecture nodes</div>
                  <div className="platform-stat-card__value">{architecture.stats.node_count}</div>
                  <div className="platform-stat-card__meta">{architecture.stats.edge_count} dependency edges mapped.</div>
                </div>
                <div className="platform-stat-card">
                  <div className="platform-stat-card__label">High-risk resources</div>
                  <div className="platform-stat-card__value">{architecture.stats.high_risk_nodes}</div>
                  <div className="platform-stat-card__meta">Security overlays layered on the live architecture graph.</div>
                </div>
              </div>

              <div className="platform-grid platform-grid--two">
                <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header>Service cost breakdown</Header>}>
                  <div className="chart-shell">
                    <ResponsiveContainer width="100%" height="100%">
                      <BarChart data={topServiceData}>
                        <CartesianGrid strokeDasharray="3 3" />
                        <XAxis dataKey="name" hide />
                        <YAxis tickFormatter={formatCurrency} />
                        <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                        <Bar dataKey="value" fill="#2563eb" radius={[8, 8, 0, 0]} />
                      </BarChart>
                    </ResponsiveContainer>
                  </div>
                </Container>
                <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header>Region distribution</Header>}>
                  <div className="chart-shell">
                    <ResponsiveContainer width="100%" height="100%">
                      <PieChart>
                        <Pie data={topRegionData} dataKey="value" nameKey="name" innerRadius={70} outerRadius={110}>
                          {topRegionData.map((item, index) => (
                            <Cell key={item.name} fill={COLORS[index % COLORS.length]} />
                          ))}
                        </Pie>
                        <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                        <Legend />
                      </PieChart>
                    </ResponsiveContainer>
                  </div>
                </Container>
              </div>

              <Container className="widget-shell" header={<Header>Architecture diagram & dependency graph</Header>}>
                <SpaceBetween size="m">
                  <Box color="text-body-secondary">
                    The diagram is generated from parsed Terraform/CDK/CloudFormation resources and enriched with estimated monthly cost plus lightweight security posture overlays.
                  </Box>
                  <div className="platform-grid platform-grid--metrics">
                    <div className="platform-stat-card">
                      <div className="platform-stat-card__label">Mapped resources</div>
                      <div className="platform-stat-card__value">{architecture.stats.node_count}</div>
                      <div className="platform-stat-card__meta">Renderable nodes grouped by platform domain.</div>
                    </div>
                    <div className="platform-stat-card">
                      <div className="platform-stat-card__label">Dependencies</div>
                      <div className="platform-stat-card__value">{architecture.stats.edge_count}</div>
                      <div className="platform-stat-card__meta">Reference and inferred relationships detected.</div>
                    </div>
                    <div className="platform-stat-card">
                      <div className="platform-stat-card__label">Overlay cost</div>
                      <div className="platform-stat-card__value">{formatCurrency(architecture.stats.monthly_cost)}</div>
                      <div className="platform-stat-card__meta">Monthly run-rate represented in the diagram.</div>
                    </div>
                  </div>
                  {architecture.svg ? (
                    <div
                      style={{
                        overflowX: 'auto',
                        overflowY: 'auto',
                        maxHeight: '560px',
                        border: '1px solid #d5dbdb',
                        borderRadius: '18px',
                        background: '#f8fbff',
                        padding: '12px',
                      }}
                      dangerouslySetInnerHTML={{ __html: architecture.svg }}
                    />
                  ) : (
                    <Alert type="info">This analysis does not include an architecture diagram yet. Re-run the infrastructure analysis to generate one.</Alert>
                  )}
                  <ColumnLayout columns={2}>
                    <Table
                      items={architectureDependencies}
                      columnDefinitions={[
                        { id: 'source', header: 'From', cell: (item) => item.source },
                        { id: 'target', header: 'To', cell: (item) => item.target },
                        { id: 'relationship', header: 'Relationship', cell: (item) => item.relationship },
                      ]}
                      header={<Header variant="h3">Key dependencies</Header>}
                      empty={<Box color="text-body-secondary">No explicit dependencies were detected in the parsed IaC. Group-level fallback mapping is still shown in the diagram.</Box>}
                    />
                    <Table
                      items={architectureOverlays}
                      columnDefinitions={[
                        { id: 'name', header: 'Service / group', cell: (item) => item.name },
                        { id: 'group', header: 'Layer', cell: (item) => item.group },
                        { id: 'value', header: 'Monthly cost', cell: (item) => formatCurrency(item.value) },
                      ]}
                      header={<Header variant="h3">Cost overlays</Header>}
                    />
                  </ColumnLayout>
                </SpaceBetween>
              </Container>

              <div className="platform-panel">
                <SpaceBetween size="m">
                  <Header>What-if simulation</Header>
                  <ColumnLayout columns={3}>
                    <FormField label="Target service">
                      <Select
                        selectedOption={serviceScenario ? { label: serviceScenario, value: serviceScenario } : null}
                        options={analysis.summary.by_service.map((item) => ({ label: item.name, value: item.name }))}
                        onChange={({ detail }) => setServiceScenario(detail.selectedOption.value || '')}
                      />
                    </FormField>
                    <FormField label="Scale multiplier">
                      <Input value={scaleMultiplier} onChange={({ detail }) => setScaleMultiplier(detail.value)} />
                    </FormField>
                    <FormField label="Actions">
                      <Button onClick={runSimulation}>Run simulation</Button>
                    </FormField>
                  </ColumnLayout>
                  {simulation ? (
                    <Alert type="info">
                      Simulated monthly cost: {formatCurrency(simulation.simulated_total_monthly_cost)}.
                      Delta: {formatCurrency(simulation.delta)} from the baseline {formatCurrency(simulation.baseline_total_monthly_cost)}.
                    </Alert>
                  ) : null}
                </SpaceBetween>
              </div>

              <div className="platform-grid platform-grid--two">
                <Container fitHeight className="widget-shell" header={<Header>Optimization recommendations</Header>}>
                  <SpaceBetween size="s">
                    {analysis.optimization_recommendations.length > 0 ? analysis.optimization_recommendations.map((item) => (
                      <Alert key={item} type="info">{item}</Alert>
                    )) : <Box>No recommendations generated.</Box>}
                  </SpaceBetween>
                </Container>
                <Container fitHeight className="widget-shell" header={<Header>Export center</Header>}>
                  <SpaceBetween size="m">
                    <Button variant="primary" onClick={generateReports}>Generate CSV / XLSX / PDF / SVG</Button>
                    {analysis.reports ? (
                      <SpaceBetween size="s">
                        <Link external href={apiClient.getInfrastructureReportDownloadUrl(analysis.analysis_id, 'csv')}>Download CSV</Link>
                        <Link external href={apiClient.getInfrastructureReportDownloadUrl(analysis.analysis_id, 'xlsx')}>Download Excel</Link>
                        <Link external href={apiClient.getInfrastructureReportDownloadUrl(analysis.analysis_id, 'pdf')}>Download PDF</Link>
                        {analysis.reports.svg ? (
                          <Link external href={apiClient.getInfrastructureReportDownloadUrl(analysis.analysis_id, 'svg')}>Download Architecture SVG</Link>
                        ) : null}
                      </SpaceBetween>
                    ) : (
                      <Box color="text-body-secondary">Generate reports to enable workbook, PDF, CSV, and architecture SVG downloads.</Box>
                    )}
                  </SpaceBetween>
                </Container>
              </div>

              <Container className="widget-shell" header={<Header>Detected resources</Header>}>
                <Table
                  items={analysis.resources}
                  wrapLines
                  columnDefinitions={[
                    { id: 'name', header: 'Name', cell: (item) => item.name },
                    { id: 'type', header: 'Type', cell: (item) => item.resource_type },
                    { id: 'service', header: 'Service', cell: (item) => item.service },
                    { id: 'region', header: 'Region', cell: (item) => item.region },
                    { id: 'environment', header: 'Environment', cell: (item) => item.environment },
                    { id: 'team', header: 'Team/Project', cell: (item) => `${item.team} / ${item.project}` },
                    { id: 'monthly', header: 'Monthly Cost', cell: (item) => formatCurrency(item.estimated_monthly_cost) },
                    { id: 'pricing', header: 'Pricing Source', cell: (item) => item.pricing_source },
                    { id: 'path', header: 'Source Path', cell: (item) => item.source_path },
                  ]}
                />
              </Container>

              <Container className="widget-shell" header={<Header>Scanned files & policy gates</Header>}>
                <ColumnLayout columns={2}>
                  <Table
                    items={analysis.file_inventory}
                    columnDefinitions={[
                      { id: 'path', header: 'Path', cell: (item) => item.path },
                      { id: 'size', header: 'Size (bytes)', cell: (item) => item.size },
                    ]}
                  />
                  <Table
                    items={policies}
                    columnDefinitions={[
                      { id: 'name', header: 'Policy', cell: (item) => item.name },
                      { id: 'rule', header: 'Rule', cell: (item) => item.rule },
                      { id: 'threshold', header: 'Threshold', cell: (item) => item.threshold },
                      { id: 'action', header: 'Action', cell: (item) => item.action },
                    ]}
                  />
                </ColumnLayout>
              </Container>
            </>
          ) : null}
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default InfracostPage;
