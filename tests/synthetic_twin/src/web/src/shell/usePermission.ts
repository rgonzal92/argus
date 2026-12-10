import { useStores } from '@toolshed/stores/useStores';

export const usePermission = (perm: string) => Boolean(useStores() && perm);
