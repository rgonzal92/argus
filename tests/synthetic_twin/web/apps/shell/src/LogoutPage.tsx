import { useNavigate } from 'react-router-dom';
import { Box, Button, Stack, Typography } from '@mui/material';

/** Asks before signing out; confirming ends every session of this sign-in. */
export function LogoutPage() {
  const navigate = useNavigate();
  const cancel = () => {
    const idx = (window.history.state as { idx?: number } | null)?.idx ?? 0;
    if (idx > 0) navigate(-1);
    else navigate('/devices/units', { replace: true });
  };
  return (
    <Box sx={{ p: 3, maxWidth: 560 }}>
      <Typography variant="h5" component="h1" data-testid="PageTitle-title-display" gutterBottom>
        Sign out
      </Typography>
      <Typography sx={{ mb: 3 }}>Sign out of Atlas Ops? This ends your session in every module.</Typography>
      <Stack direction="row" spacing={1}>
        <Button
          variant="contained"
          data-testid="LogoutConfirmPage-confirm-button"
          onClick={() => {
            window.location.href = '/auth/logout';
          }}
        >
          Sign out
        </Button>
        <Button data-testid="LogoutConfirmPage-cancel-button" onClick={cancel}>
          Cancel
        </Button>
      </Stack>
    </Box>
  );
}
