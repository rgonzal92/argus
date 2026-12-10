type Props = { variant: 'primary' | 'danger' | 'ghost'; onClick?: () => void; children?: React.ReactNode; testId?: string };

export function Button({ variant, onClick, children, testId }: Props) {
  return (
    <button className={`btn btn-${variant}`} data-testid={testId} onClick={onClick}>
      {children}
    </button>
  );
}
