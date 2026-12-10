import { createContext, useContext } from 'react';
import { BranchStore } from './BranchStore';
import { CatalogStore } from './CatalogStore';
import { MemberStore } from './MemberStore';

const stores = { branchStore: new BranchStore(), catalogStore: new CatalogStore(), memberStore: new MemberStore() };
export const StoresContext = createContext(stores);
export const useStores = () => useContext(StoresContext);
