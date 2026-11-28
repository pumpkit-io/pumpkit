import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { useInstance } from '@/features/instance/useInstance';
import { LEGAL_LINKS } from './documents';

/**
 * The legal links where the Instance has Operator details (ADR 0011). `children` are further list
 * items after them; with neither, nothing.
 */
export function LegalLinks({
  className,
  listClassName,
  linkClassName,
  newTab = false,
  children,
}: {
  className?: string;
  listClassName?: string;
  linkClassName?: string;
  newTab?: boolean;
  children?: ReactNode;
}) {
  const { operator } = useInstance();
  if (!operator && !children) return null;
  return (
    <nav aria-label={operator ? 'Legal' : 'Support'} className={className}>
      <ul className={listClassName}>
        {operator &&
          LEGAL_LINKS.map(({ path, label }) => (
            <li key={path}>
              {newTab ? (
                <a href={path} target="_blank" rel="noopener noreferrer" className={linkClassName}>
                  {label}
                </a>
              ) : (
                <Link to={path} className={linkClassName}>
                  {label}
                </Link>
              )}
            </li>
          ))}
        {children}
      </ul>
    </nav>
  );
}
