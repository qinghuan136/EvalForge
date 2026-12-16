import { useQuery } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { privateKey } from '../../app/queryClient'
import { getDatasets } from './api'

export function useDatasetList(userId: number, page: number) {
  return useQuery({
    queryKey: [...privateKey, userId, 'datasets', page],
    queryFn: ({ signal }) => getDatasets(page, signal),
  })
}

export function refreshDatasets(client: QueryClient, userId: number, datasetId?: number) {
  const key = [...privateKey, userId]
  void client.invalidateQueries({ queryKey: [...key, 'datasets'] })
  void client.invalidateQueries({ queryKey: [...key, 'all-datasets'] })
  if (datasetId !== undefined) {
    void client.invalidateQueries({ queryKey: [...key, 'dataset', datasetId] })
    void client.invalidateQueries({ queryKey: [...key, 'examples', datasetId, 'latest'] })
    void client.invalidateQueries({ queryKey: [...key, 'dataset-versions', datasetId] })
  }
}
