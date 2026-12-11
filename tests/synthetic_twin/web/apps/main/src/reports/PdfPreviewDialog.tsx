import { LoadingSpinner, testIds } from '@atlas/components';
import DownloadIcon from '@mui/icons-material/Download';
import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, useMediaQuery, useTheme } from '@mui/material';
import { useEffect, useId, useState } from 'react';
import type { ReportPreview } from '../graphql/types';

/** What the PDF is made of: the preview's title and rows. */
export type PdfReport = Pick<ReportPreview, 'title' | 'rows'>;

const fileName = (title: string) =>
  `${
    title
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-|-$/g, '') || 'report'
  }.pdf`;

/**
 * "Export PDF" (`PdfPreviewDialog-container`): posts the preview to `POST /api/reports/pdf`, shows the PDF from a
 * blob URL in an iframe, and offers it as a download.
 */
export function PdfPreviewDialog({ report, onClose }: { report: PdfReport | null; onClose: () => void }) {
  const titleId = useId();
  const narrow = useMediaQuery(useTheme().breakpoints.down('sm'));
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!report) return undefined;
    let cancelled = false;
    let made: string | null = null;
    setUrl(null);
    setError(null);
    fetch('/api/reports/pdf', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'content-type': 'application/json', accept: 'application/pdf' },
      body: JSON.stringify({ title: report.title, rows: report.rows.map(({ label, value }) => ({ label, value })) }),
    })
      .then(async (res) => {
        if (!res.ok) throw new Error(`The PDF could not be made (HTTP ${res.status}).`);
        const blob = await res.blob();
        if (cancelled) return;
        made = URL.createObjectURL(blob);
        setUrl(made);
      })
      .catch((e: unknown) => {
        if (!cancelled) setError(e instanceof Error && e.message ? e.message : 'The PDF could not be made.');
      });
    return () => {
      cancelled = true;
      if (made) URL.revokeObjectURL(made);
    };
  }, [report]);

  const title = report?.title ?? 'Report';
  return (
    <Dialog
      open={report !== null}
      onClose={onClose}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="md"
      fullScreen={narrow}
      slotProps={{ paper: testIds('PdfPreviewDialog-container') }}
    >
      <DialogTitle id={titleId} data-testid="PdfPreviewDialog-title-display">
        PDF: {title}
      </DialogTitle>
      <DialogContent>
        {!url && !error && <LoadingSpinner name="PdfPreviewDialog" label="Making the PDF" />}
        {error && (
          <Alert severity="error" data-testid="PdfPreviewDialog-error-alert">
            {error}
          </Alert>
        )}
        {url && (
          <Box sx={{ height: { xs: '60vh', md: 560 }, minWidth: 0 }}>
            <object
              data={url}
              type="application/pdf"
              title={`PDF preview: ${title}`}
              aria-label={`PDF preview: ${title}`}
              data-testid="PdfPreviewDialog-preview-frame"
              style={{ width: '100%', height: '100%', border: 0 }}
            >
              <p>This browser cannot show the PDF here. Use Download PDF.</p>
            </object>
          </Box>
        )}
      </DialogContent>
      <DialogActions sx={{ flexWrap: 'wrap', gap: 1 }}>
        {url && (
          <Button
            component="a"
            href={url}
            download={fileName(title)}
            startIcon={<DownloadIcon />}
            variant="contained"
            data-testid="PdfPreviewDialog-download-link"
          >
            Download PDF
          </Button>
        )}
        <Button onClick={onClose} data-testid="PdfPreviewDialog-close-button">
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}
