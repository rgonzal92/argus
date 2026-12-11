import { PageTitle } from '@atlas/components';
import { Box, Button, Typography } from '@mui/material';
import { Link } from 'react-router-dom';
import { useWindowTitle } from '../bridge/shell';

/** `*` (and admin pages without the right): "Not found". */
export function NotFoundPage() {
  useWindowTitle('Not found');
  return (
    <Box data-testid="NotFoundPage-container">
      <PageTitle title="Not found" />
      <Typography sx={{ mb: 2 }}>There is no page at this address, or you are not allowed to see it.</Typography>
      <Button component={Link} to="/devices/units" variant="outlined" data-testid="NotFoundPage-home-link">
        Go to units
      </Button>
    </Box>
  );
}
