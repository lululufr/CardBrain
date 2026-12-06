import type { StorageType } from './api';

export const ORDRE_LABEL: Record<string, string> = {
  couleur_nom: 'Couleur puis nom',
  nom: 'Nom',
  edition_numero: 'Édition puis numéro',
  cases_fixes: 'Cases fixes',
  aucun: 'Aucun ordre',
  deck: 'Celui du deck',
};

export const SCAN_LABEL: Record<string, string> = {
  piles: 'Tri en piles',
  page: 'Photo de page',
  rafale: 'Inventaire en rafale',
  verif: 'Vérification',
  aucun: 'Sans scan',
};

/** « Couleur puis nom · scan : tri en piles », with « (choisi) » when the scan is not the suggested one. */
export function typeSummary(t: StorageType) {
  const scan = (SCAN_LABEL[t.scan] ?? t.scan).toLowerCase();
  return `${ORDRE_LABEL[t.ordre] ?? t.ordre} · scan : ${scan}${t.scan === t.suggested_scan ? '' : ' (choisi)'}`;
}
