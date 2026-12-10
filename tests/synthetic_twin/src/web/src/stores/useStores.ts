import { createContext, useContext } from 'react';
import { BranchStore } from './BranchStore';
import { CatalogStore } from './CatalogStore';

const stores = { branchStore: new BranchStore(), catalogStore: new CatalogStore() };
export const StoresContext = createContext(stores);
export const useStores = () => useContext(StoresContext);
