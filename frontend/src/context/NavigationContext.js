import { createContext, useContext } from 'react';

export const NavigationContext = createContext({
  currentView: null,
  navigate: () => {},
  openCustomer: () => {},
});

export const useNavigation = () => useContext(NavigationContext);
