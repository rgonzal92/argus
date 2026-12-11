import { DataTable, EmptyState, LoadingSpinner, PageTitle, SelectField, dayjs } from '@atlas/components';
import { zodResolver } from '@hookform/resolvers/zod';
import PictureAsPdfIcon from '@mui/icons-material/PictureAsPdf';
import { Alert, Box, Button, Paper, TextField, Typography } from '@mui/material';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { Controller, useForm } from 'react-hook-form';
import { z } from 'zod';
import { useWindowTitle } from '../bridge/shell';
import { useReportPreviewQuery } from '../graphql/hooks';
import { useStores } from '../stores/useStores';
import { PdfPreviewDialog, type PdfReport } from './PdfPreviewDialog';

/** The report templates the server knows. */
const TEMPLATES = [
  { value: 'uptime', label: 'Uptime summary' },
  { value: 'energy', label: 'Energy by zone' },
  { value: 'alerts', label: 'Alerts raised' },
];

const DATE = /^\d{4}-\d{2}-\d{2}$/;
const schema = z
  .object({
    template: z.enum(['uptime', 'energy', 'alerts'], { error: 'Pick a report' }),
    from: z.string().regex(DATE, 'Pick a start date'),
    to: z.string().regex(DATE, 'Pick an end date'),
  })
  .refine((v) => v.to >= v.from, { path: ['to'], message: 'The end date must be on or after the start date' })
  .refine((v) => dayjs.utc(v.to).diff(dayjs.utc(v.from), 'day') <= 366, { path: ['to'], message: 'Pick at most one year' });
type ReportForm = z.infer<typeof schema>;

/** The query's variables: the dates as whole days in the org's zone. */
interface ReportParams {
  template: string;
  from: string;
  to: string;
}

/** `/reports`: pick a template and dates, preview the report as a table, export it as a PDF. */
export const ReportsPage = observer(function ReportsPage() {
  useWindowTitle('Reports');
  const { sessionStore } = useStores();
  const tz = sessionStore.timezone;
  const today = dayjs().tz(tz).format('YYYY-MM-DD');
  const { control, handleSubmit, formState } = useForm<ReportForm>({
    resolver: zodResolver(schema),
    mode: 'onTouched',
    defaultValues: { template: 'uptime', from: dayjs.utc(today).subtract(7, 'day').format('YYYY-MM-DD'), to: today },
  });
  const [params, setParams] = useState<ReportParams | null>(null);
  const [pdf, setPdf] = useState<PdfReport | null>(null);
  const preview = useReportPreviewQuery({
    variables: {
      organizationId: sessionStore.organizationId,
      template: params?.template ?? '',
      from: params?.from ?? '',
      to: params?.to ?? '',
    },
    skip: !params,
  });
  const report = params ? (preview.data?.reportPreview ?? null) : null;
  const err = (name: keyof ReportForm) => formState.errors[name]?.message;

  const run = handleSubmit((v) =>
    setParams({
      template: v.template,
      from: dayjs.tz(v.from, tz).startOf('day').toISOString(),
      to: dayjs.tz(v.to, tz).endOf('day').toISOString(),
    }),
  );

  return (
    <>
      <PageTitle title="Reports" />
      <Paper
        component="form"
        variant="outlined"
        noValidate
        aria-label="Report parameters"
        onSubmit={(e) => {
          e.preventDefault();
          void run();
        }}
        sx={{
          p: 2,
          mb: 2,
          display: 'grid',
          gap: 2,
          gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'repeat(3, minmax(0, 1fr)) auto' },
          alignItems: 'start',
        }}
      >
        <Controller
          name="template"
          control={control}
          render={({ field }) => (
            <SelectField
              label="Report"
              testId="Reports-template-select"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              options={TEMPLATES}
              error={err('template')}
            />
          )}
        />
        <Controller
          name="from"
          control={control}
          render={({ field }) => (
            <TextField
              type="date"
              label="From"
              {...field}
              size="small"
              fullWidth
              error={Boolean(err('from'))}
              helperText={err('from') ?? `In ${tz}`}
              slotProps={{ inputLabel: { shrink: true }, htmlInput: { 'data-testid': 'Reports-from-input' } }}
            />
          )}
        />
        <Controller
          name="to"
          control={control}
          render={({ field }) => (
            <TextField
              type="date"
              label="To"
              {...field}
              size="small"
              fullWidth
              error={Boolean(err('to'))}
              helperText={err('to') ?? 'Included'}
              slotProps={{ inputLabel: { shrink: true }, htmlInput: { 'data-testid': 'Reports-to-input' } }}
            />
          )}
        />
        <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
          <Button type="submit" variant="contained" data-testid="Reports-preview-button">
            Preview
          </Button>
          <Button
            variant="outlined"
            startIcon={<PictureAsPdfIcon />}
            disabled={!report || preview.loading}
            onClick={() => report && setPdf({ title: report.title, rows: report.rows })}
            data-testid="Reports-exportPdf-button"
          >
            Export PDF
          </Button>
        </Box>
      </Paper>
      {!params && (
        <EmptyState
          testId="Reports-empty-container"
          title="No preview yet."
          description="Pick a report and its dates, then press Preview."
        />
      )}
      {params && preview.loading && !report && <LoadingSpinner name="ReportPreview" label="Loading the report" />}
      {params && preview.error && (
        <Alert severity="error" data-testid="ReportPreview-error-alert">
          {preview.error.message}
        </Alert>
      )}
      {report && (
        <Box component="section" aria-labelledby="report-preview-title" data-testid="ReportPreview-container" data-itemid={report.template}>
          <Typography id="report-preview-title" variant="h6" component="h2" data-testid="ReportPreview-title-display">
            {report.title}
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            {dayjs.utc(params?.from).tz(tz).format('YYYY-MM-DD')} to {dayjs.utc(params?.to).tz(tz).format('YYYY-MM-DD')} ({tz})
          </Typography>
          <DataTable
            testId="ReportPreview-rows-table"
            caption={report.title}
            rows={report.rows}
            rowKey={(r) => r.label}
            emptyText="Nothing to report for these dates"
            columns={[
              { key: 'label', header: 'Measure', render: (r) => r.label },
              { key: 'value', header: 'Value', render: (r) => r.value },
            ]}
          />
        </Box>
      )}
      <PdfPreviewDialog report={pdf} onClose={() => setPdf(null)} />
    </>
  );
});
